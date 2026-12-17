"""Focused tests for auth.py, coordinator.py and the setup/unload wiring in __init__.py.

Unlike test_edge_block.py and test_http_errors.py, which run real requests against a
local server, these use a scripted fake session so each branch (and each message,
header, argument and boundary) is pinned down exactly. They exist to kill the mutants
mutmut finds in these modules.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, call, patch
from urllib.parse import urlsplit

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import SERVER_SOFTWARE
from homeassistant.helpers.update_coordinator import UpdateFailed
from multidict import CIMultiDict
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_energy import FakeKraken, _no_sleep

import custom_components.eon_next_home as integration
from custom_components.eon_next_home import auth
from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home.const import (
    CONF_DEVICE_ID,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    GRAPHQL_URL,
    MUTATION_OBTAIN_TOKEN,
    MUTATION_SET_DEVICE_PREFS,
    QUERY_ACCOUNTS,
    QUERY_DISPATCHES,
    QUERY_EV_DATA,
    QUERY_EV_DATA_NO_OCPP,
    QUERY_EV_DATA_WITH_DISPATCHES,
    QUERY_EV_DATA_WITH_DISPATCHES_NO_OCPP,
)

ACCOUNT = "A-1234ABCD"
HTML_HEADERS = {"Content-Type": "text/html", "Server": "CloudFront"}


# ── Fakes ──────────────────────────────────────────────────────────────────────


class _Unreadable:
    """A body that cannot be read."""

    def __init__(self, error: Exception) -> None:
        self.error = error


class FakeResponse:
    """Just enough of aiohttp.ClientResponse for auth.py and coordinator.py."""

    REASONS: ClassVar[dict[int, str]] = {
        200: "OK",
        401: "Unauthorized",
        403: "Forbidden",
        418: "I'm a teapot",
        500: "Server Error",
    }

    def __init__(self, status=200, headers=None, body="", json_data=None) -> None:
        self.status = status
        self.headers = CIMultiDict(headers or {})
        self.reason = self.REASONS.get(status, "Unknown")
        self.ok = status < 400
        self.request_info = MagicMock(name="request_info")
        self.history = ()
        self._body = body
        self._json = json_data
        self.closed = False
        self.released = False
        self.text_reads = 0

    async def text(self) -> str:
        self.text_reads += 1
        if isinstance(self._body, _Unreadable):
            raise self._body.error
        return self._body

    async def json(self) -> dict:
        return self._json

    def close(self) -> None:
        self.closed = True

    def release(self) -> None:
        self.released = True


def _blocked(**extra_headers) -> FakeResponse:
    return FakeResponse(
        403,
        {**HTML_HEADERS, **extra_headers},
        body="<html>403 ERROR Request blocked</html>",
    )


def _ok(data=None, **extra) -> FakeResponse:
    return FakeResponse(
        200, json_data={"data": data if data is not None else {}, **extra}
    )


class FakeSession:
    """Serves queued responses to post() and records each request."""

    def __init__(self, *responses: FakeResponse, connector=None) -> None:
        self.responses = list(responses)
        self.calls: list[tuple] = []
        self.timeouts: list = []
        self.connector = connector
        self.closed = False

    async def post(self, url, json=None, headers=None, **options) -> FakeResponse:
        self.calls.append((url, json, headers))
        self.timeouts.append(options.get("timeout"))
        return self.responses.pop(0)

    async def close(self) -> None:
        self.closed = True


# ── auth.create_session / set_cookie_names / is_edge_block ─────────────────────


async def test_create_session_is_private_and_cookieless() -> None:
    first, second = auth.create_session(), auth.create_session()
    try:
        assert isinstance(first, aiohttp.ClientSession)
        assert isinstance(first.cookie_jar, aiohttp.DummyCookieJar)
        assert isinstance(first.connector, aiohttp.TCPConnector)
        assert first.connector_owner  # closing the session closes its connections
        assert first.headers["User-Agent"] == SERVER_SOFTWARE
        assert (
            first.connector is not second.connector
        )  # nothing shared between sessions
    finally:
        await first.close()
        await second.close()


def test_set_cookie_names_returns_names_only() -> None:
    headers = CIMultiDict(
        [("Set-Cookie", "sid=secret-value; Path=/"), ("set-cookie", " other = x")]
    )
    assert auth.set_cookie_names(headers) == ["sid", "other"]
    assert auth.set_cookie_names(CIMultiDict({"Content-Type": "text/html"})) == []


@pytest.mark.parametrize(
    "status, content_type, expected",
    [
        (403, "text/html", True),
        (403, "text/html; charset=utf-8", True),
        (403, None, True),
        (403, "application/json", False),
        (403, "Application/JSON; charset=utf-8", False),
        (403, "application/graphql-response+json", False),
        (401, "text/html", False),
        (429, "text/html", False),
        (500, "text/html", False),
        (200, "text/html", False),
    ],
)
def test_is_edge_block(status, content_type, expected) -> None:
    headers = CIMultiDict({"Content-Type": content_type} if content_type else {})
    assert auth.is_edge_block(status, headers) is expected


def test_is_edge_block_also_reads_a_plain_dict_of_headers() -> None:
    """The coordinator passes `{}` when an error carries no headers."""
    assert auth.is_edge_block(403, {"Content-Type": "application/json"}) is False
    assert auth.is_edge_block(403, {"Content-Type": "text/html"}) is True
    assert auth.is_edge_block(403, {}) is True


# ── auth.async_post ────────────────────────────────────────────────────────────


async def test_post_sends_once_and_releases_the_response() -> None:
    response = _ok()
    session = FakeSession(response)
    async with auth.async_post(session, json={"q": 1}, headers={"H": "v"}) as got:
        assert got is response
        assert not response.released
    assert response.released
    assert session.calls == [(GRAPHQL_URL, {"q": 1}, {"H": "v"})]


async def test_every_request_has_a_time_limit() -> None:
    # aiohttp's default lets one request hang for 5 minutes
    session = FakeSession(_ok())
    async with auth.async_post(session, json={}, headers={}):
        pass
    assert session.timeouts == [aiohttp.ClientTimeout(total=60, connect=20)]
    # Connecting has its own, shorter limit, so a connection that can't be made
    # is told apart from a slow answer (see energy._is_gateway_timeout)
    assert auth.REQUEST_TIMEOUT.connect < auth.REQUEST_TIMEOUT.total


async def test_post_releases_the_response_even_if_the_body_raises() -> None:
    response = _ok()
    with pytest.raises(RuntimeError):
        async with auth.async_post(FakeSession(response), json={}, headers={}):
            raise RuntimeError("boom")
    assert response.released


async def test_post_logs_cookie_names_but_never_values(caplog) -> None:
    response = _ok()
    response.headers.add("Set-Cookie", "sid=topsecret; Path=/")
    with caplog.at_level(logging.DEBUG, logger=auth.__name__):
        async with auth.async_post(FakeSession(response), json={}, headers={}):
            pass
    assert "E.ON Next response set cookies (names only): ['sid']" in caplog.messages
    assert "topsecret" not in caplog.text


async def test_post_is_quiet_when_no_cookies_are_set(caplog) -> None:
    with caplog.at_level(logging.DEBUG, logger=auth.__name__):
        async with auth.async_post(FakeSession(_ok()), json={}, headers={}):
            pass
    assert caplog.messages == []


async def test_post_retries_a_cdn_block_on_a_fresh_connection(caplog) -> None:
    connector = MagicMock(spec=aiohttp.TCPConnector)
    first = _blocked(
        **{
            "X-Amz-Cf-Pop": "LHR1",
            "X-Amz-Cf-Id": "id1",
            "X-Cache": "Error",
            "X-Other": "no",
        }
    )
    first.headers.add("Set-Cookie", "sid=secret")
    second = _blocked()
    final = _ok({"ok": 1})
    session = FakeSession(first, second, final, connector=connector)

    with caplog.at_level(logging.WARNING, logger=auth.__name__):
        async with auth.async_post(session, json={"q": 1}, headers={"H": "v"}) as got:
            assert got is final

    assert len(session.calls) == 3
    assert all(c == (GRAPHQL_URL, {"q": 1}, {"H": "v"}) for c in session.calls)
    assert first.closed and second.closed and not final.closed
    assert final.released and not first.released
    host = urlsplit(GRAPHQL_URL).hostname
    assert connector.clear_dns_cache.call_args_list == [
        call(host, 443),
        call(host, 443),
    ]
    assert caplog.messages == [
        "E.ON Next request blocked by its CDN (HTTP 403, attempt 1 of 3); retrying on a new "
        "connection. Edge: {'X-Amz-Cf-Pop': 'LHR1', 'X-Amz-Cf-Id': 'id1', 'X-Cache': 'Error'}; "
        "cookies set (names only): ['sid']",
        "E.ON Next request blocked by its CDN (HTTP 403, attempt 2 of 3); retrying on a new "
        "connection. Edge: {}; cookies set (names only): []",
    ]
    assert "secret" not in caplog.text


async def test_post_clears_dns_for_the_urls_own_port() -> None:
    connector = MagicMock(spec=aiohttp.TCPConnector)
    session = FakeSession(_blocked(), _ok(), connector=connector)
    with patch.object(auth, "GRAPHQL_URL", "https://example.test:8443/v1/graphql/"):
        async with auth.async_post(session, json={}, headers={}):
            pass
    connector.clear_dns_cache.assert_called_once_with("example.test", 8443)


async def test_post_copes_with_a_connector_that_has_no_dns_cache() -> None:
    session = FakeSession(
        _blocked(), _ok(), connector=MagicMock()
    )  # not a TCPConnector
    async with auth.async_post(session, json={}, headers={}) as got:
        assert got.status == 200
    assert session.connector.method_calls == []


async def test_post_hands_back_the_block_after_the_last_retry() -> None:
    responses = [_blocked(), _blocked(), _blocked(), _ok()]
    session = FakeSession(*responses)
    async with auth.async_post(session, json={}, headers={}) as got:
        assert got is responses[2]  # the third attempt is not retried again
    assert len(session.calls) == 3
    assert responses[0].closed and responses[1].closed
    assert not responses[2].closed and responses[2].released
    assert responses[3] in session.responses  # never requested


async def test_post_does_not_retry_a_json_403() -> None:
    forbidden = FakeResponse(403, {"Content-Type": "application/json"})
    session = FakeSession(forbidden, _ok())
    async with auth.async_post(session, json={}, headers={}) as got:
        assert got is forbidden
    assert len(session.calls) == 1


# ── auth.async_check_response ──────────────────────────────────────────────────


async def test_check_response_passes_a_good_response_without_reading_it() -> None:
    response = _ok()
    assert await auth.async_check_response(response, "anything") is None
    assert response.text_reads == 0


async def test_check_response_raises_with_status_message_and_logs(caplog) -> None:
    response = FakeResponse(
        418,
        {
            "Retry-After": "30",
            "Server": "teapot",
            "X-Unrelated": "no",
            "X-Kraken-Correlation-ID": "cid",
        },
        body="short\n  and   stout",
    )
    response.headers.add("Set-Cookie", "a=1")
    with caplog.at_level(logging.WARNING, logger=auth.__name__):
        with pytest.raises(aiohttp.ClientResponseError) as exc:
            await auth.async_check_response(response, "tea lookup")

    err = exc.value
    assert err.status == 418
    assert err.message == "I'm a teapot during tea lookup: short and stout"
    assert err.request_info is response.request_info
    assert err.history == response.history
    assert err.headers is response.headers
    assert caplog.messages == [
        "E.ON Next tea lookup returned HTTP 418 I'm a teapot; headers "
        "{'X-Kraken-Correlation-ID': 'cid', 'Retry-After': '30', 'Server': 'teapot'}; "
        "cookies set (names only): ['a']; body: short and stout"
    ]


async def test_check_response_truncates_the_body_at_500_characters(caplog) -> None:
    with pytest.raises(aiohttp.ClientResponseError) as exc:
        await auth.async_check_response(FakeResponse(500, body="x" * 501), "q")
    assert exc.value.message == "Server Error during q: " + "x" * 500
    with pytest.raises(aiohttp.ClientResponseError) as exc:
        await auth.async_check_response(FakeResponse(500, body="y" * 500), "q")
    assert exc.value.message == "Server Error during q: " + "y" * 500


async def test_check_response_says_when_the_body_is_empty(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger=auth.__name__):
        with pytest.raises(aiohttp.ClientResponseError) as exc:
            await auth.async_check_response(FakeResponse(500, body="  \n "), "q")
    assert exc.value.message == "Server Error during q: <empty body>"
    assert caplog.messages[0].endswith("body: <empty>")


@pytest.mark.parametrize(
    "error",
    [
        aiohttp.ClientPayloadError("connection dropped"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte"),
    ],
)
async def test_check_response_survives_an_unreadable_body(error) -> None:
    with pytest.raises(aiohttp.ClientResponseError) as exc:
        await auth.async_check_response(FakeResponse(500, body=_Unreadable(error)), "q")
    assert f"<unreadable body: {error}>" in exc.value.message


# ── auth.async_obtain_token / async_get_account_numbers ────────────────────────


def _token_json(token="t", exp=42):
    return {"data": {"obtainKrakenToken": {"token": token, "payload": {"exp": exp}}}}


async def test_obtain_token_exchanges_the_key() -> None:
    session = FakeSession(FakeResponse(200, json_data=_token_json("tok", "1234")))
    token, expiry = await auth.async_obtain_token(session, "sk_live")
    assert (token, expiry) == ("tok", 1234)
    assert isinstance(expiry, int)
    assert session.calls == [
        (
            GRAPHQL_URL,
            {
                "query": MUTATION_OBTAIN_TOKEN,
                "variables": {"input": {"APIKey": "sk_live"}},
            },
            {"Content-Type": "application/json"},
        )
    ]


async def test_obtain_token_reports_http_errors_as_a_token_exchange() -> None:
    with pytest.raises(aiohttp.ClientResponseError, match="during token exchange"):
        await auth.async_obtain_token(FakeSession(FakeResponse(500, body="oops")), "k")


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"errors": [{"message": "bad key"}, {}], "data": None}, "bad key; unknown"),
        (
            {"errors": [{"message": "bad key"}], **_token_json()},
            "bad key",
        ),  # an error wins over data
        ({"data": {"obtainKrakenToken": None}}, ""),
        ({"data": None}, ""),
        ({}, ""),
    ],
)
async def test_obtain_token_rejects_a_key_that_gives_no_token(payload, message) -> None:
    with pytest.raises(auth.InvalidAuthError) as exc:
        await auth.async_obtain_token(
            FakeSession(FakeResponse(200, json_data=payload)), "k"
        )
    assert str(exc.value) == message


async def test_account_numbers_lists_every_account_with_a_number() -> None:
    accounts = [{"number": "A-1"}, {"number": None}, {}, {"number": "A-2"}]
    session = FakeSession(
        FakeResponse(200, json_data={"data": {"viewer": {"accounts": accounts}}})
    )
    assert await auth.async_get_account_numbers(session, "tok") == ["A-1", "A-2"]
    assert session.calls == [
        (
            GRAPHQL_URL,
            {"query": QUERY_ACCOUNTS},
            {"Authorization": "Bearer tok", "Content-Type": "application/json"},
        )
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"data": {"viewer": {"accounts": []}}},
        {"data": {"viewer": {"accounts": [{"number": None}]}}},
        {"data": {"viewer": {"accounts": None}}},
        {"data": {"viewer": None}},
        {"data": None},
        {},
    ],
)
async def test_account_numbers_needs_at_least_one_account(payload) -> None:
    with pytest.raises(
        auth.InvalidAuthError, match="^No E.ON Next accounts found for this API key$"
    ):
        await auth.async_get_account_numbers(
            FakeSession(FakeResponse(200, json_data=payload)), "tok"
        )


async def test_account_numbers_reports_http_errors_as_an_account_lookup() -> None:
    with pytest.raises(aiohttp.ClientResponseError, match="during account lookup"):
        await auth.async_get_account_numbers(FakeSession(FakeResponse(500)), "tok")


# ── Coordinator ────────────────────────────────────────────────────────────────

BASE_DATA = {
    "account_number": ACCOUNT,
    "api_key": "sk_live_test",
    "token": "tok",
    "token_expiry": 0,  # replaced with a time well in the future below
    "device_id": "DEV1",
}


@pytest.fixture
async def make_coord(hass):
    """Build real coordinators and close every session they open."""
    coords = []
    sessions = []

    def factory(entry=None, data=None, options=None):
        if entry is None:
            entry = MockConfigEntry(
                domain=DOMAIN,
                unique_id=ACCOUNT,
                options=options or {},
                data=data
                if data is not None
                else {**BASE_DATA, "token_expiry": int(time.time()) + 10_000},
            )
            entry.add_to_hass(hass)
        coord = coord_mod.EonNextEVCoordinator(hass, entry)
        coords.append(coord)
        sessions.append(coord._session)
        return coord

    yield factory
    for session in sessions + [c._session for c in coords]:
        await session.close()


async def test_coordinator_reads_its_settings_from_the_entry(make_coord) -> None:
    coord = make_coord(options={CONF_SCAN_INTERVAL: 7})
    assert coord.name == DOMAIN
    assert coord.update_interval == timedelta(minutes=7)
    assert coord.account_number == ACCOUNT
    assert coord.device_id == "DEV1"
    assert coord._api_key == "sk_live_test"
    assert coord._token == "tok"
    assert coord._token_expiry > time.time()


async def test_coordinator_defaults_for_an_old_entry(make_coord) -> None:
    coord = make_coord(data={"account_number": ACCOUNT})
    assert coord.update_interval == timedelta(minutes=DEFAULT_SCAN_INTERVAL)
    assert coord.device_id is None
    assert coord._api_key is None
    assert coord._token == ""
    assert coord._token_expiry == 0


async def test_coordinator_has_its_own_cookieless_session(make_coord) -> None:
    first, second = make_coord(), make_coord()
    assert isinstance(first._session, aiohttp.ClientSession)
    assert isinstance(first._session.cookie_jar, aiohttp.DummyCookieJar)
    assert first._session.connector is not second._session.connector


async def test_the_cdn_pause_lives_in_hass_data_so_a_retried_setup_keeps_it(
    hass, make_coord
) -> None:
    coord = make_coord()
    assert coord._blocked_until == 0.0

    coord._blocked_until = 1234.5
    assert hass.data[coord_mod._EDGE_BLOCK_KEY] == {coord._entry.entry_id: 1234.5}
    assert coord._blocked_until == 1234.5
    # A new coordinator for the same entry (a retried setup) sees the same pause...
    assert make_coord(entry=coord._entry)._blocked_until == 1234.5
    # ...and another entry does not
    assert make_coord()._blocked_until == 0.0

    coord._blocked_until = 0.0
    assert coord._entry.entry_id not in hass.data[coord_mod._EDGE_BLOCK_KEY]
    assert coord._blocked_until == 0.0
    coord._blocked_until = 0.0  # clearing twice is fine


async def test_close_session_closes_it_and_ignores_event_arguments(make_coord) -> None:
    coord = make_coord()
    await coord.async_close_session(MagicMock(name="stop event"))
    assert coord._session.closed


async def test_reset_session_swaps_in_a_fresh_one_and_closes_the_old(
    make_coord,
) -> None:
    coord = make_coord()
    old = coord._session
    await coord._async_reset_session()
    assert coord._session is not old
    assert old.closed
    assert not coord._session.closed
    assert isinstance(coord._session.cookie_jar, aiohttp.DummyCookieJar)


# Token handling ------------------------------------------------------------------


async def test_a_token_close_to_expiry_is_refreshed_first(make_coord) -> None:
    coord = make_coord()
    coord._session = FakeSession(_ok({"x": 1}))
    with patch.object(coord, "_do_token_refresh", AsyncMock()) as refresh:
        coord._token_expiry = int(time.time()) + 280  # within 5 minutes
        await coord.async_graphql_query("q")
        assert refresh.await_count == 1
        coord._token_expiry = int(time.time()) + 3600
        coord._session = FakeSession(_ok())
        await coord.async_graphql_query("q")
        assert refresh.await_count == 1  # not needed this time


async def test_a_token_is_refreshed_from_exactly_five_minutes_before_it_expires(
    make_coord,
) -> None:
    coord = make_coord()
    coord._token_expiry = 1300
    with patch.object(coord, "_do_token_refresh", AsyncMock()) as refresh:
        with patch.object(coord_mod.time, "time", return_value=999.5):
            await coord._ensure_valid_token()
        refresh.assert_not_awaited()
        with patch.object(coord_mod.time, "time", return_value=1000.0):
            await coord._ensure_valid_token()
        refresh.assert_awaited_once()


async def test_token_refresh_stores_and_persists_the_new_token(
    make_coord, caplog
) -> None:
    coord = make_coord()
    expiry = int(time.time()) + 9999
    with (
        caplog.at_level(logging.DEBUG, logger=coord_mod.__name__),
        patch.object(
            coord_mod, "async_obtain_token", AsyncMock(return_value=("fresh", expiry))
        ) as obtain,
    ):
        await coord._do_token_refresh()
    assert "E.ON Next access token refreshed successfully" in caplog.messages
    obtain.assert_awaited_once_with(coord._session, "sk_live_test")
    assert (coord._token, coord._token_expiry) == ("fresh", expiry)
    assert coord._entry.data["token"] == "fresh"
    assert coord._entry.data["token_expiry"] == expiry
    assert (
        coord._entry.data["api_key"] == "sk_live_test"
    )  # the rest of the entry is kept


async def test_token_refresh_without_an_api_key_asks_for_reauth(make_coord) -> None:
    coord = make_coord(data={"account_number": ACCOUNT})
    with pytest.raises(ConfigEntryAuthFailed) as exc:
        await coord._do_token_refresh()
    assert str(exc.value) == (
        "E.ON Next no longer supports email/password sign-in. Re-authenticate with your account API key."
    )


async def test_token_refresh_turns_a_rejected_key_into_reauth(make_coord) -> None:
    coord = make_coord()
    boom = auth.InvalidAuthError("revoked")
    with patch.object(coord_mod, "async_obtain_token", AsyncMock(side_effect=boom)):
        with pytest.raises(
            ConfigEntryAuthFailed, match="^E.ON Next rejected the API key: revoked$"
        ) as exc:
            await coord._do_token_refresh()
    assert exc.value.__cause__ is boom
    assert coord._token == "tok"


async def test_token_refresh_turns_a_dropped_connection_into_a_retry(
    make_coord,
) -> None:
    coord = make_coord()
    boom = aiohttp.ClientConnectionError("reset")
    with patch.object(coord_mod, "async_obtain_token", AsyncMock(side_effect=boom)):
        with pytest.raises(
            UpdateFailed, match="^Token refresh failed — connection error: reset$"
        ) as exc:
            await coord._do_token_refresh()
    assert exc.value.__cause__ is boom


@pytest.mark.parametrize(
    ("boom", "message"),
    [
        (TimeoutError(), "Timed out getting a new E.ON Next token"),
        (
            aiohttp.ClientResponseError(
                MagicMock(), (), status=504, message="Gateway Time-out"
            ),
            "Token refresh failed — E.ON Next API error 504: Gateway Time-out",
        ),
    ],
)
async def test_a_slow_or_failing_token_exchange_is_a_token_error(
    make_coord, boom, message
) -> None:
    # Told apart from the query it was for, so a readings import doesn't
    # treat it as that query being too slow
    coord = make_coord()
    with patch.object(coord_mod, "async_obtain_token", AsyncMock(side_effect=boom)):
        with pytest.raises(coord_mod.TokenRefreshError) as exc:
            await coord._do_token_refresh()
    assert str(exc.value) == message
    assert exc.value.__cause__ is boom
    assert coord._token == "tok"


async def test_a_cdn_block_on_the_token_exchange_still_pauses_requests(
    make_coord,
) -> None:
    coord = make_coord()
    coord._token_expiry = 0  # due a new token
    blocked = aiohttp.ClientResponseError(
        MagicMock(), (), status=403, headers={"Server": "cloudflare"}
    )
    with (
        patch.object(coord_mod, "async_obtain_token", AsyncMock(side_effect=blocked)),
        patch.object(coord, "_async_reset_session", AsyncMock()),
        pytest.raises(UpdateFailed, match="^E.ON Next API error 403"),
    ):
        await coord._async_graphql("q", {}, mutation=False)
    assert coord._blocked_until > 0


# GraphQL queries ---------------------------------------------------------------------


async def test_query_posts_the_query_with_a_bearer_token(make_coord) -> None:
    coord = make_coord()
    session = coord._session = FakeSession(_ok({"a": 1}), _ok({"b": 2}))

    assert await coord.async_graphql_query("query Q", {"v": 1}) == {"a": 1}
    assert await coord.async_graphql_query("query R") == {"b": 2}

    headers = {"Authorization": "Bearer tok", "Content-Type": "application/json"}
    assert session.calls == [
        (GRAPHQL_URL, {"query": "query Q", "variables": {"v": 1}}, headers),
        (GRAPHQL_URL, {"query": "query R", "variables": {}}, headers),
    ]


async def test_query_with_no_data_gives_an_empty_dict(make_coord) -> None:
    coord = make_coord()
    coord._session = FakeSession(FakeResponse(200, json_data={}))
    assert await coord.async_graphql_query("q") == {}


async def test_a_401_refreshes_the_token_and_retries_once(make_coord, caplog) -> None:
    coord = make_coord()
    session = coord._session = FakeSession(FakeResponse(401), _ok({"ok": 1}))

    async def refresh() -> None:
        coord._token = "fresh"

    with (
        caplog.at_level(logging.DEBUG, logger=coord_mod.__name__),
        patch.object(
            coord, "_do_token_refresh", AsyncMock(side_effect=refresh)
        ) as refreshed,
    ):
        assert await coord.async_graphql_query("the query", {"v": 1}) == {"ok": 1}

    assert refreshed.await_count == 1
    assert [c[2]["Authorization"] for c in session.calls] == [
        "Bearer tok",
        "Bearer fresh",
    ]
    # The retry asks the same question
    assert (
        session.calls[0][1]
        == session.calls[1][1]
        == {"query": "the query", "variables": {"v": 1}}
    )
    assert "Got 401 from GraphQL; refreshing token and retrying" in caplog.messages


async def test_a_second_401_is_an_error_not_another_retry(make_coord) -> None:
    coord = make_coord()
    coord._session = FakeSession(FakeResponse(401), FakeResponse(401), _ok())
    with patch.object(coord, "_do_token_refresh", AsyncMock()) as refreshed:
        with pytest.raises(
            UpdateFailed,
            match="^E.ON Next API error 401: Unauthorized during GraphQL query",
        ):
            await coord.async_graphql_query("q")
    assert refreshed.await_count == 1
    assert len(coord._session.calls) == 2
    assert coord._blocked_until == 0.0  # a 401 is not a CDN block


async def test_an_expired_jwt_error_refreshes_and_retries_once(
    make_coord, caplog
) -> None:
    coord = make_coord()
    expired = FakeResponse(
        200, json_data={"errors": [{"message": "Signature of JWT has Expired"}]}
    )
    session = coord._session = FakeSession(expired, _ok({"ok": 2}))
    with (
        caplog.at_level(logging.DEBUG, logger=coord_mod.__name__),
        patch.object(coord, "_do_token_refresh", AsyncMock()) as refreshed,
    ):
        assert await coord.async_graphql_query("the query", {"v": 1}) == {"ok": 2}
    assert refreshed.await_count == 1
    assert (
        session.calls[0][1]
        == session.calls[1][1]
        == {"query": "the query", "variables": {"v": 1}}
    )
    assert "JWT expired in GraphQL error; refreshing and retrying" in caplog.messages


async def test_an_expired_jwt_that_stays_expired_is_reported(make_coord) -> None:
    coord = make_coord()
    expired = {"errors": [{"message": "token expired"}]}
    coord._session = FakeSession(
        FakeResponse(200, json_data=expired), FakeResponse(200, json_data=expired)
    )
    with patch.object(coord, "_do_token_refresh", AsyncMock()) as refreshed:
        with pytest.raises(UpdateFailed, match="^GraphQL errors: token expired$"):
            await coord.async_graphql_query("q")
    assert refreshed.await_count == 1
    assert len(coord._session.calls) == 2


async def test_other_graphql_errors_are_reported_without_a_retry(make_coord) -> None:
    coord = make_coord()
    errors = {"errors": [{"message": "bad field"}, {}, {"message": "again"}]}
    coord._session = FakeSession(FakeResponse(200, json_data=errors), _ok())
    with patch.object(coord, "_do_token_refresh", AsyncMock()) as refreshed:
        with pytest.raises(
            UpdateFailed, match="^GraphQL errors: bad field; unknown; again$"
        ):
            await coord.async_graphql_query("q")
    refreshed.assert_not_awaited()
    assert len(coord._session.calls) == 1


async def test_a_graphql_error_without_a_message_is_not_taken_for_expiry(
    make_coord,
) -> None:
    coord = make_coord()
    coord._session = FakeSession(FakeResponse(200, json_data={"errors": [{}]}), _ok())
    with patch.object(coord, "_do_token_refresh", AsyncMock()) as refreshed:
        with pytest.raises(UpdateFailed, match="^GraphQL errors: unknown$"):
            await coord.async_graphql_query("q")
    refreshed.assert_not_awaited()


# Failure handling and the CDN pause ----------------------------------------------------


async def test_a_dropped_connection_becomes_an_update_failure(make_coord) -> None:
    coord = make_coord()
    boom = aiohttp.ClientConnectionError("reset by peer")
    with patch.object(coord, "_graphql_query", AsyncMock(side_effect=boom)):
        with pytest.raises(
            UpdateFailed, match="^Cannot connect to E.ON Next: reset by peer$"
        ) as exc:
            await coord.async_graphql_query("q")
    assert exc.value.__cause__ is boom


async def test_a_rejected_key_is_passed_through_untouched(make_coord) -> None:
    coord = make_coord()
    boom = ConfigEntryAuthFailed("revoked")
    with patch.object(coord, "_graphql_query", AsyncMock(side_effect=boom)):
        with pytest.raises(ConfigEntryAuthFailed) as exc:
            await coord.async_graphql_query("q")
    assert exc.value is boom


def _response_error(status, content_type="text/html", headers=True):
    return aiohttp.ClientResponseError(
        MagicMock(),
        (),
        status=status,
        message="msg",
        headers=CIMultiDict({"Content-Type": content_type}) if headers else None,
    )


@pytest.mark.parametrize(
    "error",
    [
        _response_error(500),
        _response_error(429),
        _response_error(403, "application/json"),
    ],
)
async def test_an_ordinary_http_error_does_not_pause_polling(make_coord, error) -> None:
    coord = make_coord()
    session = coord._session
    with patch.object(coord, "_graphql_query", AsyncMock(side_effect=error)):
        with pytest.raises(
            UpdateFailed, match=f"^E.ON Next API error {error.status}: msg$"
        ) as exc:
            await coord.async_graphql_query("q")
    assert exc.value.__cause__ is error
    assert coord._blocked_until == 0.0
    assert coord._session is session  # and the session is kept


@pytest.mark.parametrize(
    "headers", [True, False]
)  # a None headers attribute counts as HTML
async def test_a_cdn_block_pauses_polling_and_swaps_the_session(
    make_coord, caplog, headers
) -> None:
    coord = make_coord()
    old = coord._session
    before = time.monotonic()
    with patch.object(
        coord,
        "_graphql_query",
        AsyncMock(side_effect=_response_error(403, headers=headers)),
    ):
        with caplog.at_level(logging.WARNING, logger=coord_mod.__name__):
            with pytest.raises(UpdateFailed, match="^E.ON Next API error 403: msg$"):
                await coord.async_graphql_query("q")
    after = time.monotonic()

    assert (
        before + coord_mod.EDGE_BLOCK_BACKOFF
        <= coord._blocked_until
        <= after + coord_mod.EDGE_BLOCK_BACKOFF
    )
    assert coord_mod.EDGE_BLOCK_BACKOFF == 3600
    assert old.closed and coord._session is not old and not coord._session.closed
    assert (
        "E.ON Next's CDN is still blocking requests after retrying; pausing for 60 min"
        in caplog.messages
    )


async def test_polling_stays_paused_without_sending_anything(make_coord) -> None:
    coord = make_coord()
    coord._session = FakeSession(_ok())
    coord._blocked_until = time.monotonic() + 600.5  # about ten and a bit minutes left

    with pytest.raises(
        UpdateFailed,
        match="^E.ON Next's CDN is blocking requests; not trying again for 11 min$",
    ):
        await coord.async_graphql_query("q")
    assert coord._session.calls == []

    coord._blocked_until = time.monotonic() + 59.5
    with pytest.raises(UpdateFailed, match="for 1 min$"):
        await coord.async_graphql_query("q")


async def test_the_pause_is_over_exactly_at_its_deadline_and_not_a_moment_before(
    make_coord,
) -> None:
    coord = make_coord()
    coord._session = FakeSession(_ok({"x": 1}))
    with patch.object(coord_mod.time, "monotonic", return_value=5000.0):
        coord._blocked_until = (
            5000.5  # half a second left still pauses, and rounds up to a minute
        )
        with pytest.raises(UpdateFailed, match="for 1 min$"):
            await coord.async_graphql_query("q")
        assert coord._session.calls == []

        coord._blocked_until = 5000.0  # nothing left: go
        assert await coord.async_graphql_query("q") == {"x": 1}


async def test_polling_resumes_when_the_pause_ends_and_a_success_clears_it(
    hass, make_coord
) -> None:
    coord = make_coord()
    coord._session = FakeSession(_ok({"fine": 1}))
    coord._blocked_until = time.monotonic() - 1

    assert await coord.async_graphql_query("q") == {"fine": 1}
    assert coord._blocked_until == 0.0
    assert coord._entry.entry_id not in hass.data[coord_mod._EDGE_BLOCK_KEY]


async def test_three_blocked_requests_pause_a_retried_setup_too(
    hass, make_coord
) -> None:
    """End to end: retries fail, polling pauses, and the pause outlives the coordinator."""
    coord = make_coord()
    fake = coord._session = FakeSession(
        _blocked(), _blocked(), _blocked(), _ok(), connector=MagicMock()
    )

    with pytest.raises(
        UpdateFailed, match="^E.ON Next API error 403: Forbidden during GraphQL query: "
    ):
        await coord.async_graphql_query("q")

    assert len(fake.calls) == 3
    assert fake.closed and coord._session is not fake
    assert coord._blocked_until > time.monotonic() + 3500

    retried = make_coord(entry=coord._entry)
    retried._session = FakeSession(_ok())
    with pytest.raises(UpdateFailed, match="blocking requests"):
        await retried.async_graphql_query("q")
    assert retried._session.calls == []


# Mutations, snapshots and device info --------------------------------------------------


async def test_mutations_post_and_return_the_data(make_coord) -> None:
    coord = make_coord()
    session = coord._session = FakeSession(
        _ok({"done": True}), FakeResponse(200, json_data={})
    )

    assert await coord.async_graphql_mutation("mutation M", {"input": 1}) == {
        "done": True
    }
    assert await coord.async_graphql_mutation("mutation M", {}) == {}

    assert session.calls[0] == (
        GRAPHQL_URL,
        {"query": "mutation M", "variables": {"input": 1}},
        {"Authorization": "Bearer tok", "Content-Type": "application/json"},
    )


async def test_mutations_refresh_an_expiring_token_first(make_coord) -> None:
    coord = make_coord()
    coord._session = FakeSession(_ok())
    coord._token_expiry = 0
    with patch.object(coord, "_do_token_refresh", AsyncMock()) as refresh:
        await coord.async_graphql_mutation("m", {})
    assert refresh.await_count == 1


async def test_a_mutation_on_a_rejected_token_refreshes_and_is_sent_again(
    make_coord,
) -> None:
    coord = make_coord()
    session = coord._session = FakeSession(FakeResponse(401), _ok({"done": True}))

    async def refresh() -> None:
        coord._token = "fresh"

    with patch.object(
        coord, "_do_token_refresh", AsyncMock(side_effect=refresh)
    ) as refreshed:
        assert await coord.async_graphql_mutation("mutation M", {"v": 1}) == {
            "done": True
        }
    assert refreshed.await_count == 1
    assert [c[2]["Authorization"] for c in session.calls] == [
        "Bearer tok",
        "Bearer fresh",
    ]
    assert (
        session.calls[0][1]
        == session.calls[1][1]
        == {"query": "mutation M", "variables": {"v": 1}}
    )


async def test_a_mutation_is_sent_again_after_a_jwt_expiry_error(make_coord) -> None:
    coord = make_coord()
    expired = FakeResponse(
        200,
        json_data={
            "errors": [
                {
                    "message": "Signature of the JWT has expired.",
                    "extensions": {"errorCode": "KT-CT-1124"},
                },
            ]
        },
    )
    session = coord._session = FakeSession(expired, _ok({"done": True}))
    with patch.object(coord, "_do_token_refresh", AsyncMock()) as refreshed:
        assert await coord.async_graphql_mutation("m", {}) == {"done": True}
    assert refreshed.await_count == 1
    assert len(session.calls) == 2


@pytest.mark.parametrize(
    "error",
    [
        {"message": "The boost window has expired."},
        {"message": "Offer expired", "extensions": {"errorCode": "KT-CT-4321"}},
    ],
)
async def test_a_mutation_is_not_sent_again_for_other_expired_errors(
    make_coord, error
) -> None:
    coord = make_coord()
    session = coord._session = FakeSession(
        FakeResponse(200, json_data={"errors": [error]}), _ok()
    )
    with patch.object(coord, "_do_token_refresh", AsyncMock()) as refreshed:
        with pytest.raises(UpdateFailed, match="^GraphQL mutation failed: "):
            await coord.async_graphql_mutation("m", {})
    refreshed.assert_not_awaited()
    assert len(session.calls) == 1


async def test_a_query_still_retries_on_any_expired_error(make_coord) -> None:
    coord = make_coord()
    session = coord._session = FakeSession(
        FakeResponse(200, json_data={"errors": [{"message": "Token expired"}]}),
        _ok({"a": 1}),
    )
    with patch.object(coord, "_do_token_refresh", AsyncMock()):
        assert await coord.async_graphql_query("q") == {"a": 1}
    assert len(session.calls) == 2


async def test_a_mutation_connection_error_is_reported(make_coord) -> None:
    coord = make_coord()
    coord._session = FakeSession()
    coord._session.post = AsyncMock(side_effect=aiohttp.ClientConnectionError("reset"))
    with pytest.raises(UpdateFailed, match="^Cannot connect to E.ON Next: reset$"):
        await coord.async_graphql_mutation("m", {})


async def test_a_mutation_timeout_is_reported(make_coord) -> None:
    coord = make_coord()
    coord._session = FakeSession()
    coord._session.post = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(UpdateFailed, match="^Timed out waiting for E.ON Next$"):
        await coord.async_graphql_mutation("m", {})


class _DroppedBody(FakeResponse):
    """A 200 whose body never fully arrives."""

    async def json(self) -> dict:
        raise aiohttp.ClientPayloadError("connection dropped")


@pytest.mark.parametrize("mutation", [False, True])
async def test_a_connection_dropped_mid_answer_is_a_failed_request(
    make_coord, mutation
) -> None:
    # Not an unexpected error: UpdateFailed, so retries and ride-outs apply
    coord = make_coord()
    coord._session = FakeSession(_DroppedBody(200))
    with pytest.raises(
        UpdateFailed, match="^Lost the connection to E.ON Next: connection dropped$"
    ):
        await coord._async_graphql("q", {}, mutation=mutation)


async def test_a_mutation_respects_the_cdn_pause(make_coord) -> None:
    coord = make_coord()
    coord._blocked_until = time.monotonic() + 600
    session = coord._session = FakeSession(_ok())
    with pytest.raises(UpdateFailed, match="blocking requests"):
        await coord.async_graphql_mutation("m", {})
    assert session.calls == []


async def test_a_blocked_mutation_starts_the_cdn_pause(make_coord) -> None:
    coord = make_coord()
    coord._session = FakeSession(
        _blocked(), _blocked(), _blocked(), connector=MagicMock()
    )
    with pytest.raises(
        UpdateFailed,
        match="^E.ON Next API error 403: Forbidden during GraphQL mutation",
    ):
        await coord.async_graphql_mutation("m", {})
    assert coord._blocked_until > time.monotonic() + 3500


async def test_mutation_errors_include_krakens_validation_details(make_coord) -> None:
    coord = make_coord()
    coord._session = FakeSession(
        FakeResponse(
            200,
            json_data={
                "errors": [
                    {
                        "message": "Serializer validation error.",
                        "extensions": {
                            "errorCode": "KT-CT-1121",
                            "errorDescription": "Invalid input.",
                            "validationErrors": [
                                {
                                    "message": "All schedules must match.",
                                    "inputPath": ["input", "schedules"],
                                },
                                {"message": "No path here."},
                                "not a dict",
                            ],
                        },
                    }
                ]
            },
        )
    )
    with pytest.raises(UpdateFailed) as err:
        await coord.async_graphql_mutation("m", {})
    assert str(err.value) == (
        "GraphQL mutation failed: Serializer validation error. "
        "(Invalid input.; input.schedules: All schedules must match.; No path here.)"
    )


async def test_errors_without_details_keep_the_plain_message(make_coord) -> None:
    coord = make_coord()
    coord._session = FakeSession(
        FakeResponse(
            200,
            json_data={
                "errors": [
                    {"message": "Nope.", "extensions": {"errorDescription": "Nope."}},
                ]
            },
        )
    )
    with pytest.raises(UpdateFailed, match=r"^GraphQL mutation failed: Nope\.$"):
        await coord.async_graphql_mutation("m", {})


async def test_mutation_errors_are_reported(make_coord) -> None:
    coord = make_coord()
    errors = {"errors": [{"message": "nope"}, {}]}
    coord._session = FakeSession(FakeResponse(200, json_data=errors))
    with pytest.raises(UpdateFailed, match="^GraphQL mutation failed: nope; unknown$"):
        await coord.async_graphql_mutation("m", {})


async def test_a_failed_mutation_response_is_reported_as_a_graphql_mutation(
    make_coord,
) -> None:
    coord = make_coord()
    coord._session = FakeSession(FakeResponse(500))
    # UpdateFailed is a HomeAssistantError, so the UI shows the message
    with pytest.raises(
        UpdateFailed,
        match="^E.ON Next API error 500: Server Error during GraphQL mutation",
    ):
        await coord.async_graphql_mutation("m", {})


def _ev(dev_id="DEV1", schedules=None, **extra):
    return {
        "id": dev_id,
        "name": "My EV",
        "deviceType": "ELECTRIC_VEHICLES",
        "status": {
            "current": "LIVE",
            "currentState": "SMART_CONTROL_CAPABLE",
            "isSuspended": False,
        },
        "preferences": {"schedules": schedules} if schedules is not None else None,
        **extra,
    }


def _days(weekday=("04:00:00", "100.0"), weekend=("08:45:00", "60.0")):
    out = []
    for day in ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY"):
        out.append({"dayOfWeek": day, "time": weekday[0], "max": weekday[1]})
    for day in ("SATURDAY", "SUNDAY"):
        out.append({"dayOfWeek": day, "time": weekend[0], "max": weekend[1]})
    return out


async def test_set_preferences_sets_every_day_the_same(make_coord) -> None:
    # Kraken rejects a write whose days differ ("Serializer validation error"),
    # so a weekend that differs today is overwritten rather than passed through
    coord = make_coord()
    coord.data = {"devices": [_ev(schedules=_days())]}
    with patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate:
        await coord.async_set_preferences("06:15:30", 80, "DEV1")
    mutate.assert_awaited_once()
    mutation, variables = mutate.await_args.args
    assert mutation == MUTATION_SET_DEVICE_PREFS
    sent = variables["input"]
    assert (sent["deviceId"], sent["mode"], sent["unit"]) == (
        "DEV1",
        "CHARGE",
        "PERCENTAGE",
    )
    assert sent["schedules"] == [
        {"dayOfWeek": "MONDAY", "time": "06:15", "max": 80},
        {"dayOfWeek": "TUESDAY", "time": "06:15", "max": 80},
        {"dayOfWeek": "WEDNESDAY", "time": "06:15", "max": 80},
        {"dayOfWeek": "THURSDAY", "time": "06:15", "max": 80},
        {"dayOfWeek": "FRIDAY", "time": "06:15", "max": 80},
        {"dayOfWeek": "SATURDAY", "time": "06:15", "max": 80},
        {"dayOfWeek": "SUNDAY", "time": "06:15", "max": 80},
    ]


@pytest.mark.parametrize("schedules", [None, [], _days(weekend=("09:00:00", None))])
async def test_set_preferences_does_not_depend_on_the_stored_schedules(
    make_coord, schedules
) -> None:
    coord = make_coord()
    coord.data = {"devices": [_ev(schedules=schedules)]}
    with patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate:
        await coord.async_set_preferences("07:00", 90, "DEV1")
    sent = mutate.await_args.args[1]["input"]["schedules"]
    assert [s["dayOfWeek"] for s in sent] == [
        "MONDAY",
        "TUESDAY",
        "WEDNESDAY",
        "THURSDAY",
        "FRIDAY",
        "SATURDAY",
        "SUNDAY",
    ]
    assert {(s["time"], s["max"]) for s in sent} == {("07:00", 90)}


DISPATCHES = [
    {
        "start": "2026-12-03T21:00:00+00:00",
        "end": "2026-12-04T04:00:00+00:00",
        "type": "SMART",
        "energyAddedKwh": "-51.8",
    },
    {
        "start": "2026-12-04T05:00:00+00:00",
        "end": "2026-12-04T05:30:00+00:00",
        "type": "BOOST",
        "energyAddedKwh": None,
    },
    {
        "start": "2026-12-04T06:00:00+00:00",
        "end": "2026-12-04T06:30:00+00:00",
        "type": "OTHER",
        "energyAddedKwh": "1",
    },
]


async def test_update_fetches_devices_and_dispatches_in_one_request(make_coord) -> None:
    coord = make_coord()
    snapshot = {
        "devices": [_ev(schedules=_days())],
        "ocppConnection": {"isConnected": True},
        "flexPlannedDispatches": DISPATCHES,
    }
    with patch.object(
        coord, "async_graphql_query", AsyncMock(return_value=snapshot)
    ) as query:
        data = await coord._async_update_data()
    query.assert_awaited_once_with(
        QUERY_EV_DATA_WITH_DISPATCHES, {"accountNumber": ACCOUNT, "deviceId": "DEV1"}
    )
    # The shapes the entities read are built from the new queries
    assert data["plannedDispatches"] == [
        {
            "start": DISPATCHES[0]["start"],
            "end": DISPATCHES[0]["end"],
            "delta": "-51.8",
            "meta": {"source": "smart-charge", "location": None},
        },
        {
            "start": DISPATCHES[1]["start"],
            "end": DISPATCHES[1]["end"],
            "delta": None,
            "meta": {"source": "bump-charge", "location": None},
        },
        {
            "start": DISPATCHES[2]["start"],
            "end": DISPATCHES[2]["end"],
            "delta": "1",
            "meta": {"source": "other", "location": None},
        },
    ]
    assert data["vehicleChargingPreferences"] == {
        "weekdayTargetTime": "04:00",
        "weekdayTargetSoc": 100,
        "weekendTargetTime": "08:45",
        "weekendTargetSoc": 60,
    }
    assert data["ocppConnection"] == {"isConnected": True}
    assert data["devices"] == snapshot["devices"]


async def test_legacy_device_shape(make_coord) -> None:
    coord = make_coord()
    ev = _ev(
        vehicleBatterySize="73.50",
        chargePointPowerOutput="7.400",
        make="Tesla",
        model="Model 3",
    )
    with patch.object(
        coord,
        "async_graphql_query",
        AsyncMock(return_value={"devices": [ev], "flexPlannedDispatches": []}),
    ):
        data = await coord._async_update_data()
    assert data["registeredKrakenflexDevice"] == {
        "krakenflexDeviceId": "DEV1",
        "vehicleBatterySizeInKwh": "73.50",
        "chargePointPowerInKw": "7.400",
        "status": "Live",
    }
    assert data["vehicleChargingPreferences"] is None
    assert data["plannedDispatches"] == []


async def test_legacy_preferences_survive_a_missing_time(make_coord) -> None:
    coord = make_coord()
    sched = _days()
    sched[0]["time"] = None  # Monday
    ev = _ev(schedules=sched)
    with patch.object(
        coord,
        "async_graphql_query",
        AsyncMock(return_value={"devices": [ev], "flexPlannedDispatches": []}),
    ):
        data = await coord._async_update_data()
    assert data["vehicleChargingPreferences"]["weekdayTargetTime"] is None


async def test_update_without_a_stored_id_fetches_devices_then_dispatches(
    make_coord,
) -> None:
    data = {k: v for k, v in BASE_DATA.items() if k != "device_id"}
    coord = make_coord(data={**data, "token_expiry": 1})
    q = AsyncMock(
        side_effect=[
            {"devices": [_ev("KF-9")]},
            {"flexPlannedDispatches": DISPATCHES[:1]},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        out = await coord._async_update_data()
    assert [c.args for c in q.await_args_list] == [
        (QUERY_EV_DATA, {"accountNumber": ACCOUNT}),
        (QUERY_DISPATCHES, {"deviceId": "KF-9"}),
    ]
    assert coord.device_id == "KF-9"
    assert coord._entry.data[CONF_DEVICE_ID] == "KF-9"
    assert coord._entry.data["api_key"] == "sk_live_test"
    assert len(out["plannedDispatches"]) == 1


async def test_update_follows_a_switch_to_another_car(make_coord) -> None:
    coord = make_coord()
    # The combined request still names the old car's ID; devices now shows the new one
    q = AsyncMock(
        side_effect=[
            {"devices": [_ev("NEW")], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": DISPATCHES[:1]},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        out = await coord._async_update_data()
    assert q.await_args_list[1].args == (QUERY_DISPATCHES, {"deviceId": "NEW"})
    assert coord.device_id == "NEW"
    assert coord._entry.data[CONF_DEVICE_ID] == "NEW"
    assert out["plannedDispatches"][0]["start"] == DISPATCHES[0]["start"]


async def test_update_recovers_when_the_stored_id_is_rejected(make_coord) -> None:
    coord = make_coord()
    q = AsyncMock(
        side_effect=[
            UpdateFailed("GraphQL errors: Unable to find device for given account."),
            {"devices": [_ev("NEW")]},
            {"flexPlannedDispatches": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    assert [c.args[0] for c in q.await_args_list] == [
        QUERY_EV_DATA_WITH_DISPATCHES,
        QUERY_EV_DATA,
        QUERY_DISPATCHES,
    ]
    assert coord.device_id == "NEW"


async def test_update_treats_an_account_with_no_ev_as_having_no_devices(
    make_coord, caplog
) -> None:
    """Energy-only customers: Kraken has no device to find, which is not a failure."""
    coord = make_coord(
        data={
            **{k: v for k, v in BASE_DATA.items() if k != "device_id"},
            "token_expiry": int(time.time()) + 10_000,
        }
    )
    q = AsyncMock(
        side_effect=UpdateFailed(
            "GraphQL errors: Unable to find device for given account."
        )
    )
    with (
        caplog.at_level(logging.DEBUG, logger=coord_mod.__name__),
        patch.object(coord, "async_graphql_query", q),
    ):
        data = await coord._async_update_data()
    assert data["devices"] == []
    assert data["flexPlannedDispatches"] == []
    assert data["plannedDispatches"] == []
    q.assert_awaited_once()
    assert (
        "No EV device on the account (GraphQL errors: Unable to find device "
        "for given account.)"
    ) in caplog.messages
    coord.data = data
    assert coord.has_ev is False
    assert coord.ev_device_id is None


async def test_update_still_fails_on_other_graphql_errors_with_no_stored_device(
    make_coord,
) -> None:
    coord = make_coord(
        data={
            **{k: v for k, v in BASE_DATA.items() if k != "device_id"},
            "token_expiry": int(time.time()) + 10_000,
        }
    )
    q = AsyncMock(side_effect=UpdateFailed("GraphQL errors: Something else"))
    with patch.object(coord, "async_graphql_query", q):
        with pytest.raises(UpdateFailed, match="Something else"):
            await coord._async_update_data()


async def test_update_with_a_stored_device_that_has_gone_ends_up_with_no_ev(
    make_coord,
) -> None:
    coord = make_coord()
    err = UpdateFailed("GraphQL errors: Unable to find device for given account.")
    with patch.object(coord, "async_graphql_query", AsyncMock(side_effect=[err, err])):
        data = await coord._async_update_data()
    assert data["devices"] == []
    assert coord.device_id is None
    coord.data = data
    assert coord.has_ev is False


async def test_update_does_not_retry_connection_errors(make_coord) -> None:
    coord = make_coord()
    q = AsyncMock(side_effect=UpdateFailed("Cannot connect to E.ON Next: boom"))
    with patch.object(coord, "async_graphql_query", q):
        with pytest.raises(UpdateFailed, match="Cannot connect"):
            await coord._async_update_data()
    q.assert_awaited_once()


@pytest.mark.parametrize("snapshot", [{"devices": []}, {}, {"devices": None}])
async def test_update_without_an_ev_has_no_dispatches(make_coord, snapshot) -> None:
    data = {k: v for k, v in BASE_DATA.items() if k != "device_id"}
    coord = make_coord(data=data)
    before = dict(coord._entry.data)
    with patch.object(
        coord, "async_graphql_query", AsyncMock(return_value=snapshot)
    ) as q:
        out = await coord._async_update_data()
    q.assert_awaited_once_with(QUERY_EV_DATA, {"accountNumber": ACCOUNT})
    assert out["plannedDispatches"] == []
    assert out["registeredKrakenflexDevice"] is None
    assert dict(coord._entry.data) == before
    assert coord.device_id is None


async def test_update_leaves_the_entry_alone_when_the_car_is_unchanged(
    make_coord,
) -> None:
    coord = make_coord()
    before = dict(coord._entry.data)
    with patch.object(
        coord,
        "async_graphql_query",
        AsyncMock(return_value={"devices": [_ev("DEV1")], "flexPlannedDispatches": []}),
    ) as q:
        await coord._async_update_data()
    q.assert_awaited_once()
    assert dict(coord._entry.data) == before


async def test_drops_ocpp_connection_once_e_on_removes_it(make_coord, caplog) -> None:
    coord = make_coord()
    removed = UpdateFailed(
        "E.ON Next API error 400: Bad Request during GraphQL query: "
        "Cannot query field 'ocppConnection' on type 'Query'."
    )
    full = {"devices": [_ev("DEV1")], "flexPlannedDispatches": []}
    q = AsyncMock(side_effect=[removed, full, full])
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
        await coord._async_update_data()
    assert [c.args[0] for c in q.await_args_list] == [
        QUERY_EV_DATA_WITH_DISPATCHES,
        QUERY_EV_DATA_WITH_DISPATCHES_NO_OCPP,
        QUERY_EV_DATA_WITH_DISPATCHES_NO_OCPP,
    ]
    assert "no longer answers ocppConnection" in caplog.text


async def test_drops_ocpp_connection_on_the_devices_only_query_too(make_coord) -> None:
    data = {k: v for k, v in BASE_DATA.items() if k != "device_id"}
    coord = make_coord(data={**data, "token_expiry": int(time.time()) + 10_000})
    q = AsyncMock(
        side_effect=[
            UpdateFailed(
                "GraphQL errors: Cannot query field 'ocppConnection' on type 'Query'."
            ),
            {"devices": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    assert [c.args[0] for c in q.await_args_list] == [
        QUERY_EV_DATA,
        QUERY_EV_DATA_NO_OCPP,
    ]


def test_no_ocpp_queries_differ_only_by_ocpp_connection() -> None:
    assert (
        "ocppConnection" in QUERY_EV_DATA
        and "ocppConnection" in QUERY_EV_DATA_WITH_DISPATCHES
    )
    assert "ocppConnection" not in QUERY_EV_DATA_NO_OCPP
    assert "ocppConnection" not in QUERY_EV_DATA_WITH_DISPATCHES_NO_OCPP
    assert "flexPlannedDispatches" in QUERY_EV_DATA_WITH_DISPATCHES_NO_OCPP


async def test_still_fetches_dispatches_when_combined_query_fails_for_the_same_car(
    make_coord,
) -> None:
    coord = make_coord()
    assert coord.device_id == "DEV1"
    disp = {
        "flexPlannedDispatches": [
            {
                "start": "2026-12-03T23:30:00+00:00",
                "end": "2026-12-04T04:00:00+00:00",
                "type": "SMART",
                "energyAddedKwh": 30,
            }
        ]
    }
    q = AsyncMock(
        side_effect=[
            UpdateFailed("GraphQL errors: transient upstream error"),
            {"devices": [_ev("DEV1")]},
            disp,
        ]
    )
    with (
        patch.object(coord, "async_graphql_query", q),
        patch.object(coord, "_remember_device_id") as remember,
    ):
        data = await coord._async_update_data()
    assert [c.args[0] for c in q.await_args_list] == [
        QUERY_EV_DATA_WITH_DISPATCHES,
        QUERY_EV_DATA,
        QUERY_DISPATCHES,
    ]
    assert len(data["plannedDispatches"]) == 1
    remember.assert_not_called()


async def test_device_make_and_model_follow_a_car_switch(hass, make_coord) -> None:
    from homeassistant.helpers import device_registry as dr

    coord = make_coord()
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=coord._entry.entry_id,
        identifiers={(DOMAIN, ACCOUNT)},
        name="Driveway",
        manufacturer="Tesla",
        model="Model 3",
    )
    skoda = {**_ev("DEV1"), "make": "Skoda", "model": "Enyaq"}
    q = AsyncMock(return_value={"devices": [skoda], "flexPlannedDispatches": []})
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    device = registry.async_get(device.id)
    assert (device.name, device.manufacturer, device.model) == (
        "Driveway",
        "Skoda",
        "Enyaq",
    )

    with (
        patch.object(registry, "async_update_device") as update,
        patch.object(coord, "async_graphql_query", q),
    ):
        await coord._async_update_data()
    update.assert_not_called()  # nothing written when it already matches


async def test_device_sync_ignores_other_entries_devices(hass, make_coord) -> None:
    from homeassistant.helpers import device_registry as dr

    coord = make_coord()
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    registry = dr.async_get(hass)
    stranger = registry.async_get_or_create(
        config_entry_id=other.entry_id,
        identifiers={("other", ACCOUNT)},
        manufacturer="X",
        model="Y",
    )
    q = AsyncMock(
        return_value={
            "devices": [{**_ev("DEV1"), "make": "Skoda"}],
            "flexPlannedDispatches": [],
        }
    )
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()  # no device of ours yet: nothing to update
    assert (
        registry.async_get(stranger.id).manufacturer,
        registry.async_get(stranger.id).model,
    ) == ("X", "Y")


def _made_before_1_2(make_coord):
    """A coordinator for an entry migrated from before minor version 2."""
    return make_coord(
        data={
            **BASE_DATA,
            "token_expiry": int(time.time()) + 10_000,
            "name_device_after_vehicle": True,
        }
    )


async def test_device_info_describes_the_vehicle(make_coord) -> None:
    coord = _made_before_1_2(make_coord)
    coord.data = {
        "devices": [
            {"deviceType": "HEAT_PUMP", "name": "Pump"},
            {
                "deviceType": "ELECTRIC_VEHICLES",
                "name": "My EV",
                "id": "ev-1",
                "make": "Tesla",
                "model": "Model 3",
            },
            {"deviceType": "ELECTRIC_VEHICLES", "name": "Second", "id": "ev-2"},
        ],
    }
    info = coord.device_info
    assert info["identifiers"] == {(DOMAIN, ACCOUNT)}
    assert (info["name"], info["manufacturer"], info["model"]) == (
        "My EV",
        "Tesla",
        "Model 3",
    )
    assert info["configuration_url"] == "https://home.eonnext.com"
    assert coord.ev_device_id == "ev-1"


@pytest.mark.parametrize("data", [None, {}, {"devices": None}, {"devices": []}])
async def test_device_info_falls_back_when_there_is_nothing_yet(
    make_coord, data
) -> None:
    coord = _made_before_1_2(make_coord)
    coord.data = data
    info = coord.device_info
    assert (info["name"], info["manufacturer"], info["model"]) == (
        "E.ON Next EV",
        "E.ON Next",
        None,
    )
    assert coord.ev_device_id is None
    new = make_coord()
    new.data = data
    assert (new.device_info["name"], new.device_info["manufacturer"]) == (
        "E.ON Next",
        "E.ON Next",
    )


@pytest.mark.parametrize("flag", [None, False])
async def test_new_entries_keep_one_device_name_whichever_car_is_linked(
    make_coord, flag
) -> None:
    data = {**BASE_DATA, "token_expiry": int(time.time()) + 10_000}
    if flag is not None:
        data["name_device_after_vehicle"] = flag
    coord = make_coord(data=data)
    for name, make, model in (
        ("My Tesla", "Tesla", "Model 3"),
        ("Skoda Enyaq", "Skoda", "Enyaq"),
    ):
        coord.data = {
            "devices": [
                {
                    "deviceType": "ELECTRIC_VEHICLES",
                    "name": name,
                    "make": make,
                    "model": model,
                }
            ]
        }
        info = coord.device_info
        # The make and model follow the car; the name (and so every entity's
        # friendly name) doesn't
        assert (info["name"], info["manufacturer"], info["model"]) == (
            "E.ON Next",
            make,
            model,
        )


# ── __init__: setup, unload and reload ─────────────────────────────────────────


def _integration_entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ACCOUNT,
        data={
            "api_key": "sk_live_test",
            "token": "t",
            "token_expiry": int(time.time()) + 3600 * 24 * 365,
            "account_number": ACCOUNT,
        },
    )
    entry.add_to_hass(hass)
    return entry


async def _set_up(hass, entry, fake=None):
    fake = fake or FakeKraken()
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=lambda self, q, v=None: fake.query(self, q, v),
    ):
        ok = await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    return ok


@pytest.fixture
def spied_sessions():
    """Remember every session the coordinator creates."""
    created = []

    def spy():
        session = auth.create_session()
        created.append(session)
        return session

    with patch.object(coord_mod, "create_session", spy):
        yield created


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_unloading_the_entry_closes_its_session(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    entry = _integration_entry(hass)
    assert await _set_up(hass, entry)
    (session,) = spied_sessions
    assert not session.closed

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert session.closed
    assert not hasattr(entry, "runtime_data")
    assert entry.state is ConfigEntryState.NOT_LOADED


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_setting_up_an_older_entry_keeps_the_device_named_after_the_car(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    from homeassistant.helpers import device_registry as dr

    entry = _integration_entry(hass)
    assert entry.minor_version == 1
    # An account with an EV: only then is there a device to name
    assert await _set_up(hass, entry, _KrakenEV())
    assert entry.minor_version == 2
    assert entry.data["name_device_after_vehicle"] is True
    # Through the entry's own devices: async_get_device is deprecated (and
    # raises in tests) on newer Home Assistant
    (device,) = [
        d
        for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if (DOMAIN, ACCOUNT) in d.identifiers
    ]
    # Named after the car, not the fixed "E.ON Next" new entries get
    assert device.name == "My EV"


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_stopping_home_assistant_closes_the_session(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    entry = _integration_entry(hass)
    assert await _set_up(hass, entry)
    (session,) = spied_sessions

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    assert session.closed


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_a_failed_first_refresh_still_closes_the_session(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    entry = _integration_entry(hass)
    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=AsyncMock(side_effect=UpdateFailed("down")),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    (session,) = spied_sessions
    assert session.closed
    await hass.config_entries.async_unload(entry.entry_id)  # cancels the pending retry


@pytest.mark.parametrize("result", [True, False])
async def test_unload_returns_the_platform_unload_result(hass, result) -> None:
    entry = _integration_entry(hass)
    with patch.object(
        hass.config_entries,
        "async_unload_platforms",
        AsyncMock(return_value=result),
    ) as unload:
        assert await integration.async_unload_entry(hass, entry) is result
    unload.assert_awaited_once_with(entry, integration.PLATFORMS)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_the_entry_reloads_only_when_its_options_change(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    entry = _integration_entry(hass)
    assert await _set_up(hass, entry)

    with patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload:
        # A token refresh changes the data, which must not reload the entry
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "token": "new"}
        )
        await hass.async_block_till_done()
        reload.assert_not_awaited()

        hass.config_entries.async_update_entry(entry, options={CONF_SCAN_INTERVAL: 30})
        await hass.async_block_till_done()
        reload.assert_awaited_once_with(entry.entry_id)

    await hass.config_entries.async_unload(entry.entry_id)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_setup_registers_the_coordinators_for_the_platforms(
    recorder_mock, hass, enable_custom_integrations, spied_sessions
) -> None:
    entry = _integration_entry(hass)
    original = type(entry).async_create_background_task
    with patch.object(
        type(entry), "async_create_background_task", autospec=True, side_effect=original
    ) as background:
        assert await _set_up(hass, entry)

    data = entry.runtime_data
    assert isinstance(data.ev, coord_mod.EonNextEVCoordinator)
    assert data.ev.hass is hass
    assert data.tariffs.account_number == ACCOUNT
    assert data.consumption.account_number == ACCOUNT
    assert (
        hass.states.get("sensor.e_on_next_electricity_meter_current_rate") is not None
    )
    # The statistics import is a named background task, and a do-nothing listener keeps
    # its coordinator polling even when no entity listens
    assert f"{DOMAIN}_consumption_import" in [
        c.args[3] for c in background.call_args_list if len(c.args) > 3
    ]
    assert integration._noop in [cb for cb, _ in data.consumption._listeners.values()]
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("error", "strict", "expected"),
    [
        # no "expired" in the message: never a token expiry, strict or not
        (
            {"message": "Bad token", "extensions": {"errorCode": "KT-CT-1124"}},
            True,
            False,
        ),
        ({"message": "Bad token"}, False, False),
        ({}, False, False),
        ({"message": None}, True, False),
        # lenient (queries): any "expired" message counts
        ({"message": "The boost window has EXPIRED."}, False, True),
        # strict (mutations): needs the token code, or "jwt" / "token" in the message
        (
            {"message": "Offer expired", "extensions": {"errorCode": "KT-CT-1124"}},
            True,
            True,
        ),
        ({"message": "JWT expired"}, True, True),
        ({"message": "Token expired"}, True, True),
        (
            {"message": "Offer expired", "extensions": {"errorCode": "KT-CT-4321"}},
            True,
            False,
        ),
        ({"message": "Offer expired", "extensions": None}, True, False),
        ({"message": "Offer expired"}, True, False),
    ],
)
def test_is_token_expiry(error, strict, expected) -> None:
    assert coord_mod._is_token_expiry(error, strict=strict) is expected


def test_a_malformed_validation_error_does_not_hide_the_ones_after_it() -> None:
    error = {
        "message": "Bad.",
        "extensions": {
            "validationErrors": [
                "not a dict",
                {"inputPath": ["x"]},
                {"message": "Second.", "path": ["input", "time"]},
            ]
        },
    }
    assert coord_mod._describe_graphql_error(error) == "Bad. (input.time: Second.)"


@pytest.mark.parametrize("path", ["input.time", ("input", "time"), None, []])
def test_a_validation_path_that_is_not_a_non_empty_list_is_left_out(path) -> None:
    error = {
        "message": "Bad.",
        "extensions": {"validationErrors": [{"message": "Why.", "inputPath": path}]},
    }
    assert coord_mod._describe_graphql_error(error) == "Bad. (Why.)"


def test_legacy_keys_leave_unknown_values_as_none() -> None:
    ev = {
        "deviceType": "ELECTRIC_VEHICLES",
        "preferences": {"schedules": [{"dayOfWeek": "SATURDAY", "max": 80}]},
    }
    legacy = coord_mod._with_legacy_keys(
        {"devices": [ev], "flexPlannedDispatches": [{"start": "s"}]}
    )
    assert legacy["registeredKrakenflexDevice"]["status"] is None
    assert legacy["vehicleChargingPreferences"] == {
        "weekdayTargetTime": None,
        "weekdayTargetSoc": None,
        "weekendTargetTime": None,
        "weekendTargetSoc": 80,
    }
    assert legacy["plannedDispatches"][0]["meta"]["source"] is None


def test_legacy_preferences_exist_when_only_the_weekday_schedule_is_set() -> None:
    ev = {
        "deviceType": "ELECTRIC_VEHICLES",
        "preferences": {
            "schedules": [{"dayOfWeek": "MONDAY", "time": "07:00:00", "max": 90}]
        },
    }
    prefs = coord_mod._with_legacy_keys({"devices": [ev]})["vehicleChargingPreferences"]
    assert (prefs["weekdayTargetTime"], prefs["weekendTargetTime"]) == ("07:00", None)
    assert (
        coord_mod._with_legacy_keys({"devices": [{"deviceType": "ELECTRIC_VEHICLES"}]})[
            "vehicleChargingPreferences"
        ]
        is None
    )


# ── Mutation-testing gaps in the coordinator ───────────────────────────────────


async def test_ocpp_removal_is_remembered_and_logged_with_the_cause(
    make_coord, caplog
) -> None:
    coord = make_coord()
    removed = UpdateFailed("Cannot query field 'ocppConnection' on type 'Query'.")
    with (
        caplog.at_level(logging.WARNING),
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(side_effect=[removed, {"devices": []}]),
        ),
    ):
        await coord._async_query_ev(False, {})
    assert coord._ocpp_supported is False
    assert caplog.messages == [
        "E.ON Next no longer answers ocppConnection "
        "(Cannot query field 'ocppConnection' on type 'Query'.); Charger Online will stay unknown"
    ]


@pytest.mark.parametrize(
    ("with_dispatches", "expected"),
    [(True, QUERY_EV_DATA_WITH_DISPATCHES_NO_OCPP), (False, QUERY_EV_DATA_NO_OCPP)],
)
async def test_the_no_ocpp_query_is_sent_with_the_variables(
    make_coord, with_dispatches, expected
) -> None:
    coord = make_coord()
    coord._ocpp_supported = False
    q = AsyncMock(return_value={"ok": 1})
    with patch.object(coord, "async_graphql_query", q):
        assert await coord._async_query_ev(with_dispatches, {"deviceId": "D"}) == {
            "ok": 1
        }
    q.assert_awaited_once_with(expected, {"deviceId": "D"})


async def test_a_failed_combined_query_is_logged_before_refetching(
    make_coord, caplog
) -> None:
    coord = make_coord()
    q = AsyncMock(
        side_effect=[
            UpdateFailed("GraphQL errors: transient"),
            {"devices": [_ev("DEV1")], "flexPlannedDispatches": []},
        ]
    )
    with caplog.at_level(logging.DEBUG), patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    assert (
        "Combined EV query failed (GraphQL errors: transient); refetching devices"
        in caplog.messages
    )


async def test_update_without_an_ev_adds_an_empty_dispatch_list(make_coord) -> None:
    data = {k: v for k, v in BASE_DATA.items() if k != "device_id"}
    coord = make_coord(data=data)
    with patch.object(
        coord, "async_graphql_query", AsyncMock(return_value={"devices": []})
    ):
        out = await coord._async_update_data()
    assert out["flexPlannedDispatches"] == []


async def test_a_car_without_a_make_is_filed_under_e_on_next(hass, make_coord) -> None:
    from homeassistant.helpers import device_registry as dr

    coord = make_coord()
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=coord._entry.entry_id,
        identifiers={(DOMAIN, ACCOUNT)},
        manufacturer="Tesla",
        model="Model 3",
    )
    q = AsyncMock(return_value={"devices": [_ev("DEV1")], "flexPlannedDispatches": []})
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    assert registry.async_get(device.id).manufacturer == "E.ON Next"


async def test_the_repair_names_an_unnamed_vehicle_generically(
    hass, make_coord
) -> None:
    from homeassistant.helpers import issue_registry as ir

    coord = make_coord()
    ev = {**_ev("DEV1"), "name": None}
    ev["status"] = {**ev["status"], "currentState": "LOST_CONNECTION"}
    q = AsyncMock(return_value={"devices": [ev], "flexPlannedDispatches": []})
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"vehicle_link_problem_{coord._entry.entry_id}"
    )
    assert issue.translation_placeholders["vehicle"] == "your vehicle"


async def test_a_mutation_stays_a_mutation_after_a_401_retry(make_coord) -> None:
    coord = make_coord()
    coord._session = FakeSession(FakeResponse(401), FakeResponse(500))
    with patch.object(coord, "_do_token_refresh", AsyncMock()):
        with pytest.raises(UpdateFailed, match="during GraphQL mutation"):
            await coord.async_graphql_mutation("m", {})


async def test_a_mutation_stays_a_mutation_after_an_expiry_retry(make_coord) -> None:
    coord = make_coord()
    expired = {"errors": [{"message": "JWT has expired"}]}
    other = {"errors": [{"message": "nope"}]}
    coord._session = FakeSession(
        FakeResponse(200, json_data=expired), FakeResponse(200, json_data=other)
    )
    with patch.object(coord, "_do_token_refresh", AsyncMock()):
        with pytest.raises(UpdateFailed, match="^GraphQL mutation failed: nope$"):
            await coord.async_graphql_mutation("m", {})


class _KrakenEV(FakeKraken):
    """FakeKraken for an account that may or may not have an EV linked."""

    def __init__(self, ev_linked: bool = True) -> None:
        super().__init__()
        self.ev_linked = ev_linked

    async def query(self, _self, query, variables=None):
        if "GetEVData" in query:
            if not self.ev_linked:
                # Energy-only account: Kraken has no device to find
                raise UpdateFailed(
                    "GraphQL errors: Unable to find device for given account."
                )
            return {"devices": [_ev()], "ocppConnection": None}
        if "GetDispatches" in query:
            return {"flexPlannedDispatches": []}
        if "ChargingHistory" in query:
            return {}
        return await super().query(_self, query, variables)


def _stale_meter(hass, entry):
    """A meter device this entry no longer adds entities to, with one left on it."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{entry.data['account_number']}_oil_meter")},
    )
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.data['account_number']}_oil_rate",
        config_entry=entry,
        device_id=device.id,
    )
    return device


def _energy_device(hass, entry):
    from homeassistant.helpers import device_registry as dr

    identifier = (DOMAIN, f"{entry.data['account_number']}_energy")
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return next(d for d in devices if identifier in d.identifiers)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_a_device_still_in_use_cannot_be_deleted(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    entry = _integration_entry(hass)
    assert await _set_up(hass, entry)

    device = _energy_device(hass, entry)
    assert device is not None
    assert not await integration.async_remove_config_entry_device(hass, entry, device)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_a_device_with_only_disabled_entities_is_still_in_use(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    """Disabled entities aren't added, but they're still offered."""
    from homeassistant.helpers import entity_registry as er

    entry = _integration_entry(hass)
    assert await _set_up(hass, entry)
    device = _energy_device(hass, entry)
    registry = er.async_get(hass)
    on_device = er.async_entries_for_device(registry, device.id)
    assert on_device
    for e in on_device:
        registry.async_update_entity(
            e.entity_id, disabled_by=er.RegistryEntryDisabler.USER
        )
    # Set up again, as a reload would, so the disabled entities aren't added
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await _set_up(hass, entry)
    assert not er.async_entries_for_device(registry, device.id)

    assert not await integration.async_remove_config_entry_device(hass, entry, device)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_a_device_no_entity_uses_any_more_can_be_deleted(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    entry = _integration_entry(hass)
    stale = _stale_meter(hass, entry)
    assert await _set_up(hass, entry)

    assert await integration.async_remove_config_entry_device(hass, entry, stale)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_nothing_can_be_deleted_while_the_entry_is_not_loaded(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    entry = _integration_entry(hass)
    stale = _stale_meter(hass, entry)
    assert await _set_up(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)

    assert not await integration.async_remove_config_entry_device(hass, entry, stale)


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_another_accounts_entities_do_not_keep_a_device(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    """Only this entry's entities count, with a second account loaded first."""
    other = MockConfigEntry(
        domain=DOMAIN,
        unique_id="A-OTHER",
        data={
            "api_key": "sk_live_other",
            "token": "t",
            "token_expiry": int(time.time()) + 3600 * 24 * 365,
            "account_number": "A-OTHER",
        },
    )
    other.add_to_hass(hass)
    assert await _set_up(hass, other)
    entry = _integration_entry(hass)
    stale = _stale_meter(hass, entry)
    assert await _set_up(hass, entry)

    assert await integration.async_remove_config_entry_device(hass, entry, stale)
    # The other account's own device is still in use by it, not by this entry
    assert await integration.async_remove_config_entry_device(
        hass, entry, _energy_device(hass, other)
    )
    assert not await integration.async_remove_config_entry_device(
        hass, other, _energy_device(hass, other)
    )


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_each_platform_sends_its_changes_one_at_a_time(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    """The control platforms queue their actions; the read-only ones don't."""
    from homeassistant.helpers.entity_platform import async_get_platforms

    entry = _integration_entry(hass)
    assert await _set_up(hass, entry, _KrakenEV(ev_linked=True))

    limits = {
        p.domain: p.parallel_updates
        for p in async_get_platforms(hass, DOMAIN)
        if p.config_entry is entry
    }
    assert limits.keys() == {
        "binary_sensor",
        "number",
        "select",
        "sensor",
        "switch",
        "time",
    }
    assert limits["sensor"] is None
    assert limits["binary_sensor"] is None
    for domain in ("number", "select", "switch", "time"):
        # One slot: a second action waits for the first to finish
        assert limits[domain] is not None
        assert limits[domain]._value == 1


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_two_switch_actions_reach_eon_one_after_the_other(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    from homeassistant.helpers import entity_registry as er

    entry = _integration_entry(hass)
    assert await _set_up(hass, entry, _KrakenEV(ev_linked=True))
    switches = [
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == "switch"
    ]
    assert len(switches) == 2

    running = 0
    most = 0

    async def slow_mutation(self, mutation, variables=None):
        nonlocal running, most
        running += 1
        most = max(most, running)
        # A loop timer, not asyncio.sleep: _no_sleep patches that out everywhere
        done = hass.loop.create_future()
        hass.loop.call_later(0.01, done.set_result, None)
        await done
        running -= 1
        return {}

    coordinator = "custom_components.eon_next_home.coordinator.EonNextEVCoordinator"
    with (
        patch(f"{coordinator}.async_linked_vehicle_id", AsyncMock(return_value="d1")),
        patch(f"{coordinator}.async_graphql_mutation", slow_mutation),
        patch(f"{coordinator}.async_request_refresh", AsyncMock()),
    ):
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": switches}, blocking=True
        )

    assert most == 1


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_an_account_with_no_ev_still_sets_up_without_ev_entities(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    from homeassistant.helpers import entity_registry as er

    entry = _integration_entry(hass)
    assert await _set_up(hass, entry, _KrakenEV(ev_linked=False))

    assert entry.state is ConfigEntryState.LOADED
    stored = entry.runtime_data
    assert stored.ev.has_ev is False
    assert stored.history is None
    # The balance and payments don't need a car
    assert stored.account is not None
    # Only the energy entities exist: nothing hangs off the EV
    registered = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert registered, "the energy entities should still be created"
    assert not [e for e in registered if e.domain in ("switch", "number", "time")]


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_the_entry_reloads_when_an_ev_appears_on_an_energy_only_account(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    from homeassistant.helpers import entity_registry as er

    entry = _integration_entry(hass)
    fake = _KrakenEV(ev_linked=False)

    async def query(self, q, v=None):
        return await fake.query(self, q, v)

    with patch(
        "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query",
        new=query,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.runtime_data.ev.has_ev is False

        # A car gets linked: the next poll finds it and the entry reloads
        fake.ev_linked = True
        await entry.runtime_data.ev.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)

        assert entry.state is ConfigEntryState.LOADED
        stored = entry.runtime_data
        assert stored.ev.has_ev is True
        assert stored.history is not None
        registered = er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
        assert [e for e in registered if e.domain == "switch"]


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_setup_wires_up_the_charging_history_coordinator(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    from homeassistant.config_entries import ConfigEntry

    from custom_components.eon_next_home.history import (
        EonNextChargingHistoryCoordinator,
    )

    entry = _integration_entry(hass)
    names = []
    original = ConfigEntry.async_create_background_task

    def spy(self, hass_, target, name, *args, **kwargs):
        names.append(name)
        return original(self, hass_, target, name, *args, **kwargs)

    with patch.object(ConfigEntry, "async_create_background_task", spy):
        assert await _set_up(hass, entry, _KrakenEV())

    stored = entry.runtime_data
    assert isinstance(stored.history, EonNextChargingHistoryCoordinator)
    assert stored.history.hass is hass
    assert stored.history._ev is stored.ev
    assert f"{DOMAIN}_charging_history" in names


@patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep)
async def test_setup_reads_the_account_balance_in_the_background(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    from homeassistant.config_entries import ConfigEntry

    from custom_components.eon_next_home.account import EonNextAccountCoordinator

    entry = _integration_entry(hass)
    names = []
    original = ConfigEntry.async_create_background_task

    def spy(self, hass_, target, name, *args, **kwargs):
        names.append(name)
        return original(self, hass_, target, name, *args, **kwargs)

    with patch.object(ConfigEntry, "async_create_background_task", spy):
        assert await _set_up(hass, entry, _KrakenEV())

    stored = entry.runtime_data
    assert isinstance(stored.account, EonNextAccountCoordinator)
    assert stored.account._ev is stored.ev
    assert f"{DOMAIN}_account" in names
    assert stored.account.data["balance"] == 123.45
    # On the energy device, beside the tariffs
    balance = hass.states.get("sensor.e_on_next_energy_account_balance")
    assert balance is not None and balance.state == "123.45"
    renewal = hass.states.get("binary_sensor.e_on_next_energy_tariff_renewal_available")
    assert renewal is not None and renewal.state == "on"


async def test_a_token_timeout_is_not_split_like_a_slow_query(hass) -> None:
    # The token exchange timing out says nothing about the readings query,
    # which may never have been sent: raised as it is, the range left whole
    from datetime import UTC, datetime

    from custom_components.eon_next_home import energy

    entry = MockConfigEntry(domain=DOMAIN, unique_id=ACCOUNT, data={**BASE_DATA})
    entry.add_to_hass(hass)
    ev = coord_mod.EonNextEVCoordinator(hass, entry)
    try:
        coord = energy.EonNextConsumptionCoordinator(hass, entry, ev, MagicMock())
        start = datetime(2026, 10, 1, tzinfo=UTC)
        end = start + timedelta(days=7)
        calls = []

        async def fake_query(property_id, fuel, s, e, limit):
            calls.append((s, e))
            err = coord_mod.TokenRefreshError("Timed out getting a new E.ON Next token")
            err.__cause__ = TimeoutError()
            raise err

        coord._async_query_measurements = fake_query
        with (
            patch.object(energy.asyncio, "sleep", AsyncMock()) as sleep,
            pytest.raises(coord_mod.TokenRefreshError),
        ):
            await coord._async_query_split_on_timeout("1", "gas", start, end, 10)
        assert calls == [(start, end)]
        sleep.assert_not_awaited()
    finally:
        await ev._session.close()


async def test_a_connect_timeout_is_not_split_like_a_slow_query(hass) -> None:
    # A connection that couldn't be made in time: the query was never sent, so
    # a smaller one can't help. Raised as it is, the range left whole
    from datetime import UTC, datetime

    from custom_components.eon_next_home import energy

    entry = MockConfigEntry(domain=DOMAIN, unique_id=ACCOUNT, data={**BASE_DATA})
    entry.add_to_hass(hass)
    ev = coord_mod.EonNextEVCoordinator(hass, entry)
    try:
        coord = energy.EonNextConsumptionCoordinator(hass, entry, ev, MagicMock())
        start = datetime(2026, 10, 1, tzinfo=UTC)
        end = start + timedelta(days=7)
        calls = []

        async def fake_query(property_id, fuel, s, e, limit):
            calls.append((s, e))
            err = UpdateFailed("Cannot connect to E.ON Next: Connection timeout")
            err.__cause__ = aiohttp.ConnectionTimeoutError("Connection timeout")
            raise err

        coord._async_query_measurements = fake_query
        with (
            patch.object(energy.asyncio, "sleep", AsyncMock()) as sleep,
            pytest.raises(UpdateFailed, match="^Cannot connect"),
        ):
            await coord._async_query_split_on_timeout("1", "gas", start, end, 10)
        assert calls == [(start, end)]
        sleep.assert_not_awaited()
    finally:
        await ev._session.close()


async def test_a_gateway_timeout_on_an_odd_number_of_hours_splits_on_a_whole_hour(
    hass,
) -> None:
    from datetime import UTC, datetime

    from custom_components.eon_next_home import energy

    entry = MockConfigEntry(domain=DOMAIN, unique_id=ACCOUNT, data={**BASE_DATA})
    entry.add_to_hass(hass)
    ev = coord_mod.EonNextEVCoordinator(hass, entry)
    try:
        coord = energy.EonNextConsumptionCoordinator(hass, entry, ev, MagicMock())
        start = datetime(2026, 10, 1, tzinfo=UTC)
        end = start + timedelta(hours=13)
        calls = []

        async def fake_query(property_id, fuel, s, e, limit):
            calls.append((s, e))
            if e - s > timedelta(hours=8):
                err = UpdateFailed("E.ON Next API error 504")
                err.__cause__ = aiohttp.ClientResponseError(MagicMock(), (), status=504)
                raise err
            return []

        coord._async_query_measurements = fake_query
        with patch.object(energy.asyncio, "sleep", AsyncMock()):
            await coord._async_query_split_on_timeout("1", "gas", start, end, 10)
        middle = start + timedelta(hours=6)
        assert calls == [(start, end), (start, middle), (middle, end)]
    finally:
        await ev._session.close()
