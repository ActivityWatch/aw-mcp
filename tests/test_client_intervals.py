"""HTTP-boundary regressions backed by ActivityWatch's real event selection."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from aw_core.models import Event
from aw_datastore import Datastore
from aw_datastore.storages.memory import MemoryStorage

import aw_mcp.client as client_module
from aw_mcp.client import ActivityWatchClient

START = datetime(2026, 10, 21, 12, tzinfo=UTC)
NOW = START + timedelta(hours=2)


class FixedDateTime(datetime):
    calls = 0

    @classmethod
    def now(cls, tz=None):
        cls.calls += 1
        return NOW if tz is not None else NOW.replace(tzinfo=None)


class MemoryAPI:
    def __init__(self):
        self.store = Datastore(MemoryStorage, testing=True)
        self.requests = []
        self.afk_http_status = 200
        self.settings = {}
        for watcher, event_type in [("window", "currentwindow"), ("afk", "afkstatus")]:
            self.store.create_bucket(
                f"aw-watcher-{watcher}_test", event_type, "test", "test"
            )

    def add(self, watcher, offset, duration, data):
        self.store[f"aw-watcher-{watcher}_test"].insert(
            Event(
                timestamp=START + timedelta(seconds=offset),
                duration=timedelta(seconds=duration),
                data=data,
            )
        )

    def __call__(self, request):
        assert request.method == "GET"
        if request.url.path == "/api/0/buckets/":
            return httpx.Response(200, json=self.store.buckets())
        if request.url.path.startswith("/api/0/settings/"):
            key = request.url.path.split("/")[4]
            if key not in self.settings:
                return httpx.Response(404)
            return httpx.Response(200, json=self.settings[key])
        bucket_id = request.url.path.split("/")[4]
        params = dict(request.url.params)
        self.requests.append((bucket_id, params))
        if bucket_id == "aw-watcher-afk_test" and self.afk_http_status != 200:
            return httpx.Response(self.afk_http_status, json={"error": "synthetic"})
        start = datetime.fromisoformat(params["start"]) if "start" in params else None
        end = datetime.fromisoformat(params["end"]) if "end" in params else None
        events = self.store[bucket_id].get(
            limit=int(params.get("limit", -1)), starttime=start, endtime=end
        )
        return httpx.Response(200, json=[event.to_json_dict() for event in events])


@pytest.fixture
def memory_client(monkeypatch):
    FixedDateTime.calls = 0
    monkeypatch.setattr(client_module, "datetime", FixedDateTime)
    api = MemoryAPI()
    client = ActivityWatchClient(host="127.0.0.1", port=5600)
    client._hostname = "test"
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(api))
    try:
        yield client, api
    finally:
        client.close()


def test_timeline_clips_two_hour_event_to_requested_half_hour(memory_client):
    client, api = memory_client
    api.add("window", -3600, 7200, {"app": "Code", "title": "synthetic"})
    timeline = client.get_timeline(
        START.isoformat(), (START + timedelta(minutes=30)).isoformat()
    )
    assert timeline.total_seconds == 1800
    assert len(timeline.events) == 1
    event = timeline.events[0]
    assert datetime.fromisoformat(event.timestamp) == START
    assert event.duration == 1800
    assert event.app == "Code"
    assert event.title == "synthetic"


def test_timeline_clips_each_boundary_and_excludes_zero_intersections(memory_client):
    client, api = memory_client
    for offset, duration, app in [
        (-600, 1200, "left"),
        (1200, 1200, "right"),
        (-1200, 600, "outside-before"),
        (2400, 600, "outside-after"),
        (-60, 60, "ends-at-start"),
        (1800, 60, "starts-at-end"),
        (900, 0, "zero"),
    ]:
        api.add("window", offset, duration, {"app": app})
    timeline = client.get_timeline("2026-10-21T12:00:00", "2026-10-21T12:30:00")
    assert [(e.app, e.duration) for e in timeline.events] == [
        ("left", 600),
        ("right", 600),
    ]
    assert [datetime.fromisoformat(e.timestamp) for e in timeline.events] == [
        START,
        START + timedelta(minutes=20),
    ]
    assert timeline.total_seconds == 1200


@pytest.mark.parametrize(
    ("afk_events", "active", "afk", "unknown"),
    [
        ([(3600, 3600, "afk")], 0, 0, 60),
        ([], 0, 0, 60),
        ([(0, 60, "not-afk")], 60, 0, 0),
        ([(0, 60, "afk")], 0, 60, 0),
        ([(0, 20, "not-afk"), (20, 10, "afk")], 20, 10, 30),
        ([(0, 60, "unrecognized")], 0, 0, 60),
        ([(0, 40, "not-afk"), (20, 40, "not-afk")], 60, 0, 0),
        ([(0, 40, "afk"), (20, 40, "afk")], 0, 60, 0),
        ([(0, 40, "not-afk"), (20, 40, "afk")], 20, 20, 20),
        ([(-30, 50, "not-afk"), (20, 70, "afk")], 20, 40, 0),
    ],
    ids=[
        "disjoint",
        "missing",
        "active",
        "afk",
        "partial",
        "unrecognized",
        "duplicate-active",
        "duplicate-afk",
        "contradictory",
        "crossing-window",
    ],
)
def test_summary_classifies_only_window_overlap(
    memory_client, afk_events, active, afk, unknown
):
    client, api = memory_client
    api.add("window", 0, 60, {"app": "Code"})
    for offset, duration, status in afk_events:
        api.add("afk", offset, duration, {"status": status})

    summary = client.get_activity_summary(START.isoformat())

    assert summary.total_seconds == 60
    assert [(app.app, app.seconds, app.percentage) for app in summary.apps] == [
        ("Code", 60, 100)
    ]
    assert summary.active_seconds == active
    assert summary.afk_seconds == afk
    assert summary.unknown_seconds == unknown
    assert summary.active_seconds + summary.afk_seconds + summary.unknown_seconds == 60


def test_summary_clips_boundaries_and_uses_one_end_for_both_fetches(memory_client):
    client, api = memory_client
    api.add("window", -3600, 14400, {"app": "Code"})
    api.add("afk", -3600, 14400, {"status": "not-afk"})

    summary = client.get_activity_summary("30m")

    assert summary.total_seconds == 1800
    assert summary.apps[0].seconds == 1800
    assert summary.active_seconds == 1800
    assert summary.afk_seconds == summary.unknown_seconds == 0
    assert FixedDateTime.calls == 1
    assert len(api.requests) == 2
    for _, params in api.requests:
        assert datetime.fromisoformat(params["start"]) == NOW - timedelta(minutes=30)
        assert datetime.fromisoformat(params["end"]) == NOW
    assert api.requests[0][1] == api.requests[1][1]


def test_summary_raw_window_totals_keep_overlapping_records(memory_client):
    client, api = memory_client
    api.add("window", 0, 60, {"app": "Code"})
    api.add("window", 30, 60, {"app": "Terminal"})
    api.add("afk", 0, 90, {"status": "not-afk"})
    summary = client.get_activity_summary("2026-10-21T12:00:00")
    assert summary.total_seconds == 120
    assert {app.app: app.seconds for app in summary.apps} == {
        "Code": 60,
        "Terminal": 60,
    }
    assert {app.percentage for app in summary.apps} == {50}
    assert summary.active_seconds == 120
    assert summary.afk_seconds == summary.unknown_seconds == 0


def test_summary_missing_afk_bucket_is_unknown(memory_client):
    client, api = memory_client
    api.add("window", 0, 60, {"app": "Code"})
    api.afk_http_status = 404
    summary = client.get_activity_summary(START.isoformat())
    assert summary.total_seconds == 60
    assert summary.active_seconds == summary.afk_seconds == 0
    assert summary.unknown_seconds == 60


@pytest.mark.parametrize("status", [401, 500])
def test_summary_afk_http_errors_are_not_hidden(memory_client, status):
    client, api = memory_client
    api.add("window", 0, 60, {"app": "Code"})
    api.afk_http_status = status
    with pytest.raises(httpx.HTTPStatusError) as error:
        client.get_activity_summary(START.isoformat())
    assert error.value.response.status_code == status


@pytest.mark.parametrize(
    "since", ["-1h", "2026-10-21T15:00:00Z", "2026-10-21T14:00:00Z"]
)
def test_summary_rejects_future_start(memory_client, since):
    client, api = memory_client
    with pytest.raises(ValueError):
        client.get_activity_summary(since)
    assert not api.requests


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-10-21T12:30:00Z", "2026-10-21T12:00:00Z"),
        ("2026-10-21T12:00:00Z", "2026-10-21T12:00:00Z"),
    ],
)
def test_timeline_rejects_reversed_or_empty_ranges(memory_client, start, end):
    client, api = memory_client
    with pytest.raises(ValueError):
        client.get_timeline(start, end)
    assert not api.requests


def test_summary_without_window_coverage_counts_no_afk_time(memory_client):
    client, api = memory_client
    api.add("afk", 0, 3600, {"status": "afk"})
    summary = client.get_activity_summary(START.isoformat())
    assert not summary.apps
    assert summary.total_seconds == 0
    assert summary.active_seconds == summary.afk_seconds == summary.unknown_seconds == 0


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-10-21T15:00:00Z", "2026-10-21T16:00:00Z"),
        ("2026-10-21T12:00:00Z", "2026-10-21T15:00:00Z"),
    ],
)
def test_timeline_allows_explicit_future_bounds(memory_client, start, end):
    client, api = memory_client
    requested_start = datetime.fromisoformat(start)
    offset = (requested_start - START).total_seconds()
    api.add("window", offset - 60, 120, {"app": "Code"})
    timeline = client.get_timeline(start, end)
    assert timeline.total_seconds == 60
    assert datetime.fromisoformat(timeline.events[0].timestamp) == requested_start
    _, params = api.requests[0]
    assert datetime.fromisoformat(params["start"]) == requested_start
    assert datetime.fromisoformat(params["end"]) == datetime.fromisoformat(end)


def test_timeline_clipping_preserves_nested_window_records(memory_client):
    client, api = memory_client
    api.add("window", 0, 120, {"app": "Code"})
    api.add("window", 30, 30, {"app": "Terminal"})
    timeline = client.get_timeline(
        START.isoformat(), (START + timedelta(seconds=60)).isoformat()
    )
    assert [(event.app, event.duration) for event in timeline.events] == [
        ("Code", 60),
        ("Terminal", 30),
    ]
    assert timeline.total_seconds == 90


@pytest.mark.parametrize("status", ["not-afk", "afk"])
def test_summary_classifies_each_overlapping_window_record(memory_client, status):
    client, api = memory_client
    api.add("window", 0, 120, {"app": "Code"})
    api.add("window", 30, 30, {"app": "Terminal"})
    api.add("afk", 0, 60, {"status": status})
    summary = client.get_activity_summary(START.isoformat())
    assert summary.total_seconds == 150
    assert summary.active_seconds == (90 if status == "not-afk" else 0)
    assert summary.afk_seconds == (90 if status == "afk" else 0)
    assert summary.unknown_seconds == 60
