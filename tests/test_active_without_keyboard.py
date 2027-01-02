"""What counts as active without the keyboard, as on the Activity page.

Both callers run on a real in-memory datastore; the canonical query runs in
ActivityWatch's own query engine.
"""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from aw_core.models import Event
from aw_datastore import Datastore
from aw_datastore.storages.memory import MemoryStorage
from aw_query import query as run_query

from aw_mcp.client import ActivityWatchClient

START = datetime(2026, 1, 1, 12, tzinfo=UTC)
END = START + timedelta(hours=1)


def _active_minutes(
    caller,
    browsers=None,
    computers=("desk",),
    pattern=None,
    hostname="desk",
    front_app="Google Chrome",
    cover_the_hour=True,
):
    """An hour of video; the keyboard was used for the first ten minutes."""
    store = Datastore(MemoryStorage, testing=True)

    def insert(bucket_id, bucket_type, hostname, *events):
        bucket = store.create_bucket(bucket_id, bucket_type, "test", hostname)
        for start, stop, data in events:
            bucket.insert(
                Event(
                    timestamp=START + timedelta(minutes=start),
                    duration=timedelta(minutes=stop - start),
                    data=data,
                )
            )

    for other in computers[1:]:
        insert(f"aw-watcher-afk_{other}", "afkstatus", other)
    insert(
        f"aw-watcher-window_{hostname}",
        "currentwindow",
        hostname,
        (0, 40, {"app": front_app, "title": "video 2048"}),
        (40, 60, {"app": "Zoom", "title": 'call; "team"'}),
    )
    insert(
        f"aw-watcher-afk_{hostname}",
        "afkstatus",
        hostname,
        (0, 10, {"status": "not-afk"}),
        (10, 60, {"status": "afk"}),
    )
    for bucket_id, (bucket_host, minutes) in (browsers or {}).items():
        tab = {"url": "https://example.com/", "title": "video"}
        spans = []
        if minutes:
            spans.append((0, minutes, {**tab, "audible": True}))
        if cover_the_hour and minutes < 60:
            spans.append((minutes, 60, {**tab, "audible": False}))
        if spans:
            insert(bucket_id, "web.tab.current", bucket_host, *spans)

    def respond(request):
        path = request.url.path.removeprefix("/api/0/")
        if path == "buckets/":
            return httpx.Response(200, json=store.buckets())
        if path == "settings/always_active_pattern" and pattern is not None:
            return httpx.Response(200, json=pattern)
        if path.startswith("settings/"):
            return httpx.Response(404)
        if path == "query/":
            body = json.loads(request.content)
            start, end = map(datetime.fromisoformat, body["timeperiods"][0].split("/"))
            events = run_query("test", "\n".join(body["query"]), start, end, store)
            return httpx.Response(200, json=[[e.to_json_dict() for e in events]])
        params = request.url.params
        events = store[path.split("/")[1]].get(
            starttime=datetime.fromisoformat(params["start"]),
            endtime=datetime.fromisoformat(params["end"]),
        )
        return httpx.Response(200, json=[e.to_json_dict() for e in events])

    client = ActivityWatchClient(host="127.0.0.1", port=5600)
    client._hostname = hostname
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(respond))
    try:
        if caller == "canonical":
            events = client.get_canonical_events(START, END)
            return round(sum(event.duration for event in events) / 60)
        summary = client.get_activity_summary(since=START.isoformat())
        assert summary.total_seconds == 3600
        assert summary.unknown_seconds == 0
        assert summary.active_seconds + summary.afk_seconds == 3600
        return round(summary.active_seconds / 60)
    finally:
        client.close()


both = pytest.mark.parametrize("caller", ["summary", "canonical"])


@both
@pytest.mark.parametrize(
    "browsers, minutes, computers",
    [
        # bucket ID -> (hostname, minutes with sound)
        ({}, 10, ["desk"]),
        ({"aw-watcher-web-chrome_desk": ("desk", 30)}, 30, ["desk"]),
        # Chrome is in front for 40 minutes; later sound is in the background.
        ({"aw-watcher-web-chrome_desk": ("desk", 55)}, 40, ["desk"]),
        # Old extensions don't know the computer's name.
        ({"aw-watcher-web-chrome": ("unknown", 30)}, 30, ["desk"]),
        # ... so with a second computer, the sound could be from there.
        ({"aw-watcher-web-chrome": ("unknown", 30)}, 10, ["desk", "other"]),
        ({"aw-watcher-web-chrome_other": ("other", 30)}, 10, ["desk"]),
        # A browser that was not in front.
        ({"aw-watcher-web-firefox_desk": ("desk", 30)}, 10, ["desk"]),
    ],
)
def test_sound_in_the_browser_in_front_is_active(caller, browsers, minutes, computers):
    assert _active_minutes(caller, browsers, computers) == minutes


@both
@pytest.mark.parametrize(
    "pattern, minutes",
    [
        ("", 10),
        ("Zoom|Meet", 30),  # an app
        ("vid.o", 40),  # a title
        ('call; "team"', 30),  # characters that end a statement or a string
        (r"\d{4}", 40),
        (2048, 40),  # how older web UIs stored the text "2048"
        ("(", 10),  # not a regex
        (r"\\", 10),  # a trailing backslash must not end the AQL string
    ],
)
def test_always_active_pattern(caller, pattern, minutes):
    assert _active_minutes(caller, pattern=pattern) == minutes


@both
def test_sound_and_pattern_together_keep_the_app_names(caller):
    # period_union() empties the data of its input, which hid the apps from the pattern.
    sound = {"aw-watcher-web-chrome_desk": ("desk", 30)}
    assert _active_minutes(caller, sound, pattern="Chrome|Zoom") == 60


@both
def test_a_later_bucket_of_the_same_browser_still_counts(caller):
    # Sorted order keeps aw-watcher-web-chrome_desk and drops _desk_old.
    # Only the later bucket has sound past the ten minutes of typing.
    # No silent tail: an event that only sits there would keep the later
    # bucket's sound out, which is what the Activity page does on overlap.
    browsers = {
        "aw-watcher-web-chrome_desk": ("desk", 10),
        "aw-watcher-web-chrome_desk_old": ("desk", 30),
    }
    assert _active_minutes(caller, browsers, cover_the_hour=False) == 30


@both
@pytest.mark.parametrize(
    "front_app, minutes",
    [("Google Chrome", 30), ("Microsoft Edge", 10)],
)
def test_browser_name_in_the_hostname_does_not_select_that_browser(
    caller, front_app, minutes
):
    # "edge" is in "knowledge-pc", not in the watcher name.
    browsers = {"aw-watcher-web-chrome_knowledge-pc": ("knowledge-pc", 30)}
    assert (
        _active_minutes(
            caller,
            browsers,
            hostname="knowledge-pc",
            front_app=front_app,
        )
        == minutes
    )
