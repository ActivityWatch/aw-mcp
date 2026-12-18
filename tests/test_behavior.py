"""Tests for the privacy-preserving behavioral summary."""

from datetime import datetime, timedelta, UTC

from aw_mcp.behavior import summarize_behavior
from aw_mcp.models import AfkEvent, CanonicalEvent

NOW = datetime(2026, 10, 7, 20, 0, tzinfo=UTC)


def event(
    minutes_ago: float,
    duration: float,
    app: str = "code",
    category: tuple[str, ...] = ("Work", "Programming"),
) -> CanonicalEvent:
    return CanonicalEvent(NOW - timedelta(minutes=minutes_ago), duration, app, category)


def test_summarizes_five_fields_without_titles_or_urls():
    events = [
        event(25, 600, "Firefox", ("Work", "Research")),
        event(14.75, 300, "Code", ("Work", "Programming")),
        event(9.5, 570, "Code", ("Work", "Programming")),
    ]

    summary = summarize_behavior(events, [], NOW)

    assert summary is not None
    assert summary.current_task == "Work/Programming"
    assert summary.recent_focus_seconds == 870
    assert summary.work_session_seconds == 1470
    assert summary.context_switches_per_hour == 2.4
    assert summary.primary_tool == "Code"
    assert not hasattr(summary, "title")
    assert not hasattr(summary, "url")


def test_long_afk_resets_work_session():
    events = [event(60, 600), event(20, 600)]
    afk = [AfkEvent(NOW - timedelta(minutes=40), 600, "afk")]

    summary = summarize_behavior(events, afk, NOW)

    assert summary is not None
    assert summary.work_session_seconds == 600


def test_private_category_falls_back_to_app():
    summary = summarize_behavior(
        [event(10, 600, "Signal", ("Private", "Messages"))], [], NOW
    )

    assert summary is not None
    assert summary.current_task == "Signal"


def test_quality_gate_rejects_insufficient_observation():
    assert summarize_behavior([event(2, 120)], [], NOW) is None


def test_quality_gate_rejects_majority_unknown_app():
    events = [event(10, 400, "unknown"), event(3, 200, "Code")]
    assert summarize_behavior(events, [], NOW) is None


def test_quality_gate_rejects_stale_unless_machine_is_afk():
    events = [event(20, 600)]
    assert summarize_behavior(events, [], NOW) is None

    afk = [AfkEvent(NOW - timedelta(minutes=10), 600, "afk")]
    assert summarize_behavior(events, afk, NOW) is not None


def test_quality_gate_rejects_malformed_events():
    naive = CanonicalEvent(datetime(2026, 10, 7, 19, 55), 600, "Code")
    negative = event(5, -1)
    assert summarize_behavior([naive], [], NOW) is None
    assert summarize_behavior([negative], [], NOW) is None
