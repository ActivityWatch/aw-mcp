"""What a new user's assistant is told when the data is old, missing or large."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

import aw_mcp.client as client_module
import aw_mcp.server as server
from aw_mcp.client import ActivityWatchClient


def _event(seconds_ago: float, duration: float, **data) -> dict:
    start = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    return {"timestamp": start.isoformat(), "duration": duration, "data": data}


@pytest.fixture
def serve(monkeypatch):
    """Point the MCP tools at a fake server; a bucket set to None does not exist."""

    def start(window=None, afk=None, error=None):
        def handle(request: httpx.Request) -> httpx.Response:
            if error is not None:
                raise error
            if request.url.path == "/api/0/buckets/":
                return httpx.Response(200, json={})
            if request.url.path.startswith("/api/0/settings/"):
                return httpx.Response(404)
            events = window if "window" in request.url.path else afk
            if events is None:
                return httpx.Response(404, json={"message": "no such bucket"})
            # Like the real server: newest first, then cut to the limit.
            events = sorted(events, key=lambda e: e["timestamp"], reverse=True)
            limit = int(request.url.params.get("limit", -1))
            return httpx.Response(200, json=events[:limit] if limit > 0 else events)

        client = ActivityWatchClient(host="127.0.0.1", port=5600)
        client._hostname = "pc"
        client._client = httpx.Client(transport=httpx.MockTransport(handle))
        monkeypatch.setattr(server, "_client", client)

    return start


def test_a_stopped_watcher_is_not_reported_as_now(serve):
    day = 86400
    serve(
        window=[_event(3 * day, 600, app="Firefox", title="x")],
        afk=[_event(3 * day, 600, status="not-afk")],
    )
    activity = json.loads(server.get_current_activity())
    assert activity["app"] == "Firefox"
    assert activity["is_current"] is False
    assert activity["afk_status"] == "unknown"
    assert activity["last_seen_seconds_ago"] == pytest.approx(3 * day - 600, abs=5)
    afk = json.loads(server.get_afk_status())
    assert (afk["status"], afk["is_current"]) == ("not-afk", False)


def test_reading_without_input_is_still_current(serve):
    # "not-afk" ends at the last input, up to the AFK timeout (3 minutes) ago.
    serve(
        window=[_event(600, 599, app="Reader", title="x")],
        afk=[_event(600, 430, status="not-afk")],
    )
    activity = json.loads(server.get_current_activity())
    assert (activity["is_current"], activity["afk_status"]) == (True, "not-afk")
    assert json.loads(server.get_afk_status())["is_current"] is True


def test_summary_counts_every_event_of_a_long_range(serve):
    count = 12_000
    serve(
        window=[
            _event(30 * (i + 1), 30, app="New" if i < 10_000 else "Old", title="x")
            for i in range(count)
        ],
        afk=[],
    )
    summary = json.loads(server.get_activity_summary("7d"))
    assert summary["total_seconds"] == pytest.approx(30 * count, abs=60)
    assert {app["app"] for app in summary["apps"]} == {"New", "Old"}


def test_timeline_over_the_limit_is_refused_not_cut(serve, monkeypatch):
    monkeypatch.setattr(client_module, "_MAX_TIMELINE_EVENTS", 3)
    now = datetime.now(UTC)
    window = ((now - timedelta(hours=1)).isoformat(), now.isoformat())
    events = [_event(60 * (i + 1), 30, app="A", title="x") for i in range(4)]
    serve(window=events[:3])
    assert len(json.loads(server.get_timeline(*window))["events"]) == 3
    serve(window=events)
    assert "shorter range" in json.loads(server.get_timeline(*window))["error"]
    assert "shorter range" in json.loads(server.get_enriched_timeline(*window))["error"]


def test_no_afk_watcher_still_gives_the_current_window(serve):
    serve(window=[_event(60, 59, app="Firefox", title="x")], afk=None)
    activity = json.loads(server.get_current_activity())
    assert (activity["app"], activity["afk_status"]) == ("Firefox", "unknown")
    assert json.loads(server.get_afk_status())["status"] == "unknown"


def test_no_window_watcher_names_the_bucket_and_the_setting(serve):
    serve(window=None, afk=None)
    for answer in (server.get_current_activity(), server.get_activity_summary()):
        error = json.loads(answer)["error"]
        assert "aw-watcher-window_pc" in error and "AW_HOSTNAME" in error


@pytest.mark.parametrize("kind", [httpx.ReadTimeout, httpx.WriteTimeout])
def test_slow_server_is_not_called_unreachable(serve, kind):
    serve(error=kind("timed out"))
    error = json.loads(server.get_current_activity())["error"]
    assert "did not answer within 30 seconds" in error
    assert "if you gave one" in error


@pytest.mark.parametrize("kind", [httpx.ConnectError, httpx.ConnectTimeout])
def test_absent_server_is_called_unreachable(serve, kind):
    serve(error=kind("refused"))
    assert "Is ActivityWatch running?" in server.get_current_activity()


def test_since_out_of_range_is_an_answer(serve):
    serve(window=[], afk=[])
    assert (
        "Invalid 'since'"
        in json.loads(server.get_activity_summary("9999999d"))["error"]
    )


@pytest.mark.parametrize(
    ("host", "uses_proxy"),
    [
        ("127.0.0.1", False),
        ("localhost", False),
        ("[::1]", False),
        ("192.168.1.5", True),
        ("127.example.com", True),
    ],
)
def test_local_requests_ignore_the_proxy(monkeypatch, host, uses_proxy):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    with ActivityWatchClient(host=host) as client:
        assert client._client.trust_env is uses_proxy


@pytest.mark.anyio
async def test_the_model_is_told_how_times_are_read():
    tools = {tool.name: tool.description for tool in await server.mcp.list_tools()}
    for name in ("get_activity_summary", "get_timeline", "get_enriched_timeline"):
        assert "offset" in tools[name] and "UTC" in tools[name]


@pytest.fixture
def anyio_backend():
    return "asyncio"
