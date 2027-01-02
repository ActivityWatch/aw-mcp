"""Tests for the ActivityWatch client."""

from unittest.mock import MagicMock

import pytest

from aw_mcp.client import ActivityWatchClient, _parse_since
from datetime import UTC, datetime


# --- Unit tests for _parse_since ---


def test_parse_since_minutes():
    dt = _parse_since("30m")
    from datetime import datetime

    assert abs((datetime.now(UTC) - dt).total_seconds() - 1800) < 5


def test_parse_since_hours():
    dt = _parse_since("2h")
    from datetime import datetime

    assert abs((datetime.now(UTC) - dt).total_seconds() - 7200) < 5


def test_parse_since_days():
    dt = _parse_since("1d")
    from datetime import datetime

    assert abs((datetime.now(UTC) - dt).total_seconds() - 86400) < 5


def test_parse_since_iso():
    dt = _parse_since("2026-07-24T10:00:00Z")
    assert dt.year == 2026
    assert dt.month == 7
    assert dt.day == 24


def test_parse_since_invalid():
    with pytest.raises(ValueError, match="Invalid 'since' value"):
        _parse_since("not-a-duration")


# --- Unit tests with mocked HTTP ---

MOCK_WINDOW_EVENTS = [
    {
        "id": 1,
        "timestamp": "2026-07-24T22:30:00+00:00",
        "duration": 120.0,
        "data": {"app": "firefox", "title": "GitHub — Mozilla Firefox"},
    },
    {
        "id": 2,
        "timestamp": "2026-07-24T22:28:00+00:00",
        "duration": 60.0,
        "data": {"app": "kitty", "title": "bash"},
    },
]

MOCK_AFk_EVENTS = [
    {
        "id": 10,
        "timestamp": "2026-07-24T22:30:00+00:00",
        "duration": 120.0,
        "data": {"status": "not-afk"},
    }
]

MOCK_INFO = {"hostname": "testhost", "version": "v0.13.2", "testing": False}


def _make_client_with_mocks(get_side_effect):
    client = ActivityWatchClient(host="127.0.0.1", port=5600)
    client._client = MagicMock()
    client._hostname = "testhost"
    mock_response = MagicMock()
    mock_response.json.side_effect = get_side_effect
    mock_response.raise_for_status.return_value = None
    client._client.get.return_value = mock_response
    return client


def test_get_current_activity_mock(monkeypatch):
    class JustAfterTheLastEvent(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 24, 22, 32, 5, tzinfo=UTC)

    monkeypatch.setattr("aw_mcp.client.datetime", JustAfterTheLastEvent)
    call_count = [0]
    responses = [MOCK_WINDOW_EVENTS[:1], MOCK_AFk_EVENTS[:1]]

    def side_effect():
        r = responses[call_count[0]]
        call_count[0] += 1
        return r

    client = _make_client_with_mocks(side_effect)
    result = client.get_current_activity()
    assert result.app == "firefox"
    assert result.afk_status == "not-afk"
    assert "github" in result.title.lower()


def test_get_activity_summary_mock():
    # Then the bucket list and the always active pattern, both empty.
    responses = [MOCK_WINDOW_EVENTS, MOCK_AFk_EVENTS, {}, None]
    call_count = [0]

    def side_effect():
        r = responses[call_count[0]]
        call_count[0] += 1
        return r

    client = _make_client_with_mocks(side_effect)
    summary = client.get_activity_summary(since="2026-07-24T22:00:00Z")
    assert summary.total_seconds == 180.0
    assert len(summary.apps) == 2
    assert summary.apps[0].app == "firefox"
    assert summary.apps[0].seconds == 120.0


def test_get_afk_status_mock():
    def side_effect():
        return MOCK_AFk_EVENTS[:1]

    client = _make_client_with_mocks(side_effect)
    status = client.get_afk_status()
    assert status.status == "not-afk"
    assert status.duration_seconds == 120.0


def test_get_timeline_mock():
    responses = [MOCK_WINDOW_EVENTS]
    call_count = [0]

    def side_effect():
        r = responses[call_count[0]]
        call_count[0] += 1
        return r

    client = _make_client_with_mocks(side_effect)
    timeline = client.get_timeline(
        start="2026-07-24T22:00:00Z",
        end="2026-07-24T23:00:00Z",
    )
    assert timeline.total_seconds == 180.0
    # API returns newest-first; client reverses to chronological
    assert timeline.events[0].app == "kitty"
    assert timeline.events[1].app == "firefox"


def test_get_canonical_events_uses_query_endpoint():
    from datetime import datetime

    client = ActivityWatchClient(host="127.0.0.1", port=5600)
    client._client = MagicMock()
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = [
        [
            {
                "timestamp": "2026-10-07T19:55:00+00:00",
                "duration": 300,
                "data": {"app": "Code", "$category": ["Work", "Programming"]},
            }
        ]
    ]
    client._client.post.return_value = response
    client._client.get.return_value.json.return_value = None
    start = datetime(2026, 10, 7, 19, 0, tzinfo=UTC)
    end = datetime(2026, 10, 7, 20, 0, tzinfo=UTC)

    events = client.get_canonical_events(start, end, hostname="bob")

    assert events[0].category == ("Work", "Programming")
    call = client._client.post.call_args
    assert call.args[0].endswith("/api/0/query/")
    assert call.kwargs["json"]["timeperiods"] == [
        f"{start.isoformat()}/{end.isoformat()}"
    ]
    query = "\n".join(call.kwargs["json"]["query"])
    assert "aw-watcher-window_bob" in query
    assert query.endswith("RETURN = events;")


def test_get_afk_events_returns_chronological_events():
    from datetime import datetime

    client = _make_client_with_mocks(lambda: list(reversed(MOCK_AFk_EVENTS)))
    start = datetime(2026, 7, 24, 22, 0, tzinfo=UTC)
    end = datetime(2026, 7, 24, 23, 0, tzinfo=UTC)

    events = client.get_afk_events(start, end)

    assert events[0].status == "not-afk"
    _, kwargs = client._client.get.call_args
    assert kwargs["params"]["start"] == start.isoformat()
    assert kwargs["params"]["end"] == end.isoformat()


def test_connection_error():
    import httpx

    client = ActivityWatchClient(host="127.0.0.1", port=19999)
    mock_http = MagicMock()
    mock_http.get.side_effect = httpx.ConnectError("refused")
    client._client = mock_http
    client._hostname = "testhost"

    with pytest.raises(ConnectionError, match="not reachable"):
        client.get_current_activity()


# --- Integration tests (skipped if AW not running) ---


@pytest.fixture
def live_client():
    """Return a client connected to the live AW server, or skip if unavailable."""
    client = ActivityWatchClient()
    try:
        client._get("/info")
    except ConnectionError:
        pytest.skip("ActivityWatch server not running")
    yield client
    client.close()


def test_live_get_current_activity(live_client):
    result = live_client.get_current_activity()
    assert result.app  # non-empty
    assert result.afk_status in {"afk", "not-afk", "unknown"}


def test_live_get_activity_summary(live_client):
    result = live_client.get_activity_summary(since="24h")
    assert result.total_seconds >= 0
    assert isinstance(result.apps, list)


def test_live_get_afk_status(live_client):
    result = live_client.get_afk_status()
    assert result.status in {"afk", "not-afk", "unknown"}
    assert result.duration_seconds >= 0


@pytest.mark.parametrize(
    "settings",
    [
        None,
        [],
        "missing",
        [{"name": ["Custom"], "rule": {"type": "regex", "regex": "Code"}}],
    ],
)
def test_canonical_categories_use_configured_server(settings, monkeypatch):
    import aw_client
    import httpx
    from datetime import datetime

    def reject_default_client(*args, **kwargs):
        raise AssertionError("Category lookup escaped the configured server")

    monkeypatch.setattr(aw_client, "ActivityWatchClient", reject_default_client)
    seen = []

    def respond(request):
        assert str(request.url).startswith("http://configured.invalid:1234/api/0/")
        seen.append(request.url.path)
        if request.url.path.endswith("/settings/classes"):
            if settings == "missing":
                return httpx.Response(404)
            return (
                httpx.Response(200, content="null")
                if settings is None
                else httpx.Response(200, json=settings)
            )
        if request.url.path.endswith("/buckets/"):
            return httpx.Response(200, json={})
        if request.url.path.endswith("/settings/always_active_pattern"):
            return httpx.Response(404)
        assert request.url.path.endswith("/query/")
        import json

        query = "\n".join(json.loads(request.content)["query"])
        assert "categorize(events," in query
        if settings and settings != "missing":
            assert "Custom" in query
        else:
            assert "Work" in query
        return httpx.Response(200, json=[[]])

    client = ActivityWatchClient(host="configured.invalid", port=1234)
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(respond))
    try:
        assert (
            client.get_canonical_events(
                datetime(2026, 10, 7, 19, tzinfo=UTC),
                datetime(2026, 10, 7, 20, tzinfo=UTC),
                hostname="testhost",
            )
            == []
        )
    finally:
        client.close()
    assert seen == [
        "/api/0/settings/classes",
        "/api/0/buckets/",
        "/api/0/settings/always_active_pattern",
        "/api/0/query/",
    ]


def test_get_canonical_events_non_ascii_and_pinned_buckets():
    import json
    from datetime import datetime
    import httpx

    seen_queries: list[str] = []
    settings = [
        {
            "name": ["Person", "Bjäreholt"],
            "rule": {"type": "regex", "regex": r"Bjäreholt|foo;bar|C:\\"},
        },
        {
            "name": ["Bad;Name"],
            "rule": {"type": "regex", "regex": "skipme"},
        },
        {
            "name": ["Dev", "C:\\"],
            "rule": {"type": "regex", "regex": "skipme2"},
        },
    ]

    def respond(request):
        if request.url.path.endswith("/settings/classes"):
            return httpx.Response(200, json=settings)
        if request.url.path.endswith("/buckets/"):
            return httpx.Response(200, json={})
        if request.url.path.endswith("/settings/always_active_pattern"):
            return httpx.Response(404)
        assert request.url.path.endswith("/query/")
        query = "\n".join(json.loads(request.content)["query"])
        seen_queries.append(query)
        return httpx.Response(200, json=[[]])

    client = ActivityWatchClient(host="configured.invalid", port=1234)
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(respond))
    try:
        client.get_canonical_events(
            datetime(2026, 12, 17, 10, tzinfo=UTC),
            datetime(2026, 12, 17, 11, tzinfo=UTC),
            hostname="A",
        )
    finally:
        client.close()

    assert len(seen_queries) == 1
    query = seen_queries[0]
    # Exact bucket ids pinned — no substring-matching find_bucket()
    assert "find_bucket(" not in query
    assert 'query_bucket("aw-watcher-window_A")' in query
    assert 'query_bucket("aw-watcher-afk_A")' in query
    # Non-ASCII rules preserved literally (AQL does not decode \uXXXX)
    assert "Bjäreholt" in query
    assert "\\u00e4" not in query
    # Semicolon in regex escaped, trailing backslash guarded, semicolon in name skipped
    assert "foo\\x3bbar" in query
    assert "C:\\\\(?:)" in query
    assert "Bad;Name" not in query
    assert "skipme2" not in query


@pytest.mark.parametrize(
    "rule",
    [
        [["Q"], {"type": "regex", "regex": '\\"'}],
        [["Q"], {"type": "regex", "regex": '\\\\"'}],
        [["Q"], {"type": "regex", "regex": '"hi"'}],
        [["Q"], {"type": "regex", "regex": "a\\\\b\\d+"}],
        [['Say "hi"'], {"type": "regex", "regex": "x"}],
    ],
)
def test_category_rules_round_trip_through_aql_parser(rule):
    """aw-server's AQL parser decodes only \\" in strings; quotes and backslashes survive."""
    from datetime import datetime

    from aw_query.query2 import query

    from aw_mcp.client import _aql_category_rules

    now = datetime.now(UTC)
    literal = _aql_category_rules([rule])
    assert query("t", f"RETURN = {literal};", now, now, None) == [rule]
