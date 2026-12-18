"""Tests for the MCP server tool definitions."""

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch


from aw_mcp.enrichment import MockScreenContextProvider, ScreenContextCapture
from aw_mcp.models import (
    ActivitySummary,
    AfkStatus,
    AppUsage,
    CurrentActivity,
    ScreenRegion,
    Timeline,
    TimelineEvent,
)


def test_get_current_activity_tool():
    """Server tool returns valid JSON with expected fields."""
    mock_result = CurrentActivity(
        app="firefox",
        title="GitHub — Mozilla Firefox",
        afk_status="not-afk",
        since_timestamp="2026-07-24T22:30:00+00:00",
        since_seconds_ago=30.0,
    )
    with patch("aw_mcp.server._get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.get_current_activity.return_value = mock_result
        mock_get_client.return_value = mock_client

        from aw_mcp.server import get_current_activity

        result = get_current_activity()
        data = json.loads(result)

    assert data["app"] == "firefox"
    assert data["afk_status"] == "not-afk"
    assert data["since_seconds_ago"] == 30.0


def test_get_activity_summary_tool():
    mock_result = ActivitySummary(
        total_seconds=3600.0,
        apps=[AppUsage(app="firefox", seconds=2400.0, percentage=66.7)],
        afk_seconds=600.0,
        active_seconds=2940.0,
        unknown_seconds=60.0,
    )
    with patch("aw_mcp.server._get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.get_activity_summary.return_value = mock_result
        mock_get_client.return_value = mock_client

        from aw_mcp.server import get_activity_summary

        result = get_activity_summary(since="1h")
        data = json.loads(result)

    assert data["total_seconds"] == 3600.0
    assert data["apps"][0]["app"] == "firefox"
    assert data["unknown_seconds"] == 60.0
    mock_client.get_activity_summary.assert_called_once_with(since="1h")


def test_get_afk_status_tool():
    mock_result = AfkStatus(
        status="afk",
        duration_seconds=900.0,
        since_timestamp="2026-07-24T22:30:00+00:00",
    )
    with patch("aw_mcp.server._get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.get_afk_status.return_value = mock_result
        mock_get_client.return_value = mock_client

        from aw_mcp.server import get_afk_status

        result = get_afk_status()
        data = json.loads(result)

    assert data["status"] == "afk"
    assert data["duration_seconds"] == 900.0


def test_get_timeline_tool():
    mock_result = Timeline(
        events=[
            TimelineEvent(
                timestamp="2026-07-24T22:00:00+00:00",
                duration=120.0,
                app="kitty",
                title="bash",
            )
        ],
        total_seconds=120.0,
    )
    with patch("aw_mcp.server._get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.get_timeline.return_value = mock_result
        mock_get_client.return_value = mock_client

        from aw_mcp.server import get_timeline

        result = get_timeline(start="2026-07-24T22:00:00Z", end="2026-07-24T23:00:00Z")
        data = json.loads(result)

    assert len(data["events"]) == 1
    assert data["events"][0]["app"] == "kitty"
    assert data["total_seconds"] == 120.0


def test_connection_error_returns_json_error():
    with patch("aw_mcp.server._get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.get_current_activity.side_effect = ConnectionError(
            "server not reachable"
        )
        mock_get_client.return_value = mock_client

        from aw_mcp.server import get_current_activity

        result = get_current_activity()
        data = json.loads(result)

    assert "error" in data
    assert "reachable" in data["error"]


def test_get_enriched_timeline_tool_filters_to_interval_and_keeps_privacy_boundary():
    mock_timeline = Timeline(
        events=[
            TimelineEvent(
                timestamp="2026-10-01T10:00:00+00:00",
                duration=120.0,
                app="kitty",
                title="pytest",
            ),
            TimelineEvent(
                timestamp="2026-10-01T10:05:00+00:00",
                duration=60.0,
                app="ActivityWatch",
                title="afk",
            ),
        ],
        total_seconds=180.0,
    )
    provider = MockScreenContextProvider(
        captures=[
            ScreenContextCapture(
                capture_id="cap-in-1",
                captured_at=datetime(2026, 10, 1, 10, 0, 0, tzinfo=UTC),
                duration_seconds=40.0,
                text="TOP_SECRET_ALPHA pytest failure in terminal",
                ocr_confidence=0.9,
                screen_region=ScreenRegion(0.0, 0.0, 1.0, 1.0, "terminal"),
            ),
            ScreenContextCapture(
                capture_id="cap-in-2",
                captured_at=datetime(2026, 10, 1, 10, 0, 40, tzinfo=UTC),
                duration_seconds=40.0,
                text="TOP_SECRET_ALPHA traceback in terminal",
                ocr_confidence=0.8,
                screen_region=ScreenRegion(0.0, 0.0, 1.0, 1.0, "terminal"),
            ),
            ScreenContextCapture(
                capture_id="cap-outside",
                captured_at=datetime(2026, 10, 1, 10, 2, 5, tzinfo=UTC),
                duration_seconds=10.0,
                text="TOP_SECRET_OUTSIDE markdown browser issue",
                ocr_confidence=0.7,
                screen_region=ScreenRegion(0.1, 0.1, 0.5, 0.5, "browser-content"),
            ),
        ]
    )

    with patch("aw_mcp.server._get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.get_timeline.return_value = mock_timeline
        mock_get_client.return_value = mock_client

        with patch("aw_mcp.server._get_screen_context_provider", return_value=provider):
            from aw_mcp.server import get_enriched_timeline

            result = get_enriched_timeline(
                start="2026-10-01T10:00:00Z",
                end="2026-10-01T10:06:00Z",
            )
            data = json.loads(result)

    assert data["total_seconds"] == 180.0
    assert len(data["events"]) == 2
    enriched = data["events"][0]
    assert enriched["screen_context"]["capture_ids"] == ["cap-in-1", "cap-in-2"]
    assert enriched["alignment_confidence"] == 0.667
    assert enriched["content_classification"]["content_type"] == "code"
    assert "testing" in enriched["content_classification"]["topic_hints"]
    assert "TOP_SECRET_ALPHA" not in result
    assert "TOP_SECRET_OUTSIDE" not in result

    afk_event = data["events"][1]
    assert afk_event["screen_context"] is None
    assert afk_event["content_classification"] is None
    assert afk_event["alignment_confidence"] == 0.0


def test_get_enriched_timeline_respects_classification_toggle():
    mock_timeline = Timeline(
        events=[
            TimelineEvent(
                timestamp="2026-10-01T11:00:00+00:00",
                duration=100.0,
                app="firefox",
                title="docs",
            )
        ],
        total_seconds=100.0,
    )
    provider = MockScreenContextProvider(
        captures=[
            ScreenContextCapture(
                capture_id="cap-docs",
                captured_at=datetime(2026, 10, 1, 11, 0, 0, tzinfo=UTC),
                duration_seconds=20.0,
                text="TOP_SECRET_DOC markdown notes",
                ocr_confidence=0.95,
                screen_region=ScreenRegion(0.1, 0.1, 0.4, 0.4, "editor"),
            )
        ]
    )

    with patch("aw_mcp.server._get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.get_timeline.return_value = mock_timeline
        mock_get_client.return_value = mock_client

        with patch("aw_mcp.server._get_screen_context_provider", return_value=provider):
            from aw_mcp.server import get_enriched_timeline

            result = get_enriched_timeline(
                start="2026-10-01T11:00:00Z",
                end="2026-10-01T11:02:00Z",
                include_classification=False,
            )
            data = json.loads(result)

    assert len(data["events"]) == 1
    assert data["total_seconds"] == 100.0
    assert data["events"][0]["screen_context"]["capture_ids"] == ["cap-docs"]
    assert data["events"][0]["content_classification"] is None
    assert data["events"][0]["alignment_confidence"] == 0.2


def test_get_enriched_timeline_respects_min_alignment():
    mock_timeline = Timeline(
        events=[
            TimelineEvent(
                timestamp="2026-10-01T11:00:00+00:00",
                duration=100.0,
                app="firefox",
                title="docs",
            )
        ],
        total_seconds=100.0,
    )
    provider = MockScreenContextProvider(
        captures=[
            ScreenContextCapture(
                capture_id="cap-docs",
                captured_at=datetime(2026, 10, 1, 11, 0, 0, tzinfo=UTC),
                duration_seconds=20.0,
                text="TOP_SECRET_DOC markdown notes",
                ocr_confidence=0.95,
                screen_region=ScreenRegion(0.1, 0.1, 0.4, 0.4, "editor"),
            )
        ]
    )

    with patch("aw_mcp.server._get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.get_timeline.return_value = mock_timeline
        mock_get_client.return_value = mock_client

        with patch("aw_mcp.server._get_screen_context_provider", return_value=provider):
            from aw_mcp.server import get_enriched_timeline

            result = get_enriched_timeline(
                start="2026-10-01T11:00:00Z",
                end="2026-10-01T11:02:00Z",
                min_alignment=0.3,
                include_classification=False,
            )
            data = json.loads(result)

    assert data["events"] == []
    assert data["total_seconds"] == 100.0


def test_get_enriched_timeline_rejects_invalid_min_alignment():
    from aw_mcp.server import get_enriched_timeline

    data = json.loads(
        get_enriched_timeline(
            start="2026-10-01T11:00:00Z",
            end="2026-10-01T11:02:00Z",
            min_alignment=1.5,
        )
    )

    assert "error" in data
    assert "min_alignment" in data["error"]


def test_invalid_timeline_range_returns_json_error():
    from aw_mcp.server import get_timeline

    with patch("aw_mcp.server._get_client") as mock_get_client:
        mock_get_client.return_value.get_timeline.side_effect = ValueError(
            "start must be before end"
        )
        result = json.loads(
            get_timeline(start="2026-10-21T13:00:00Z", end="2026-10-21T12:00:00Z")
        )
    assert result == {"error": "start must be before end"}


def test_every_tool_declares_itself_read_only():
    """Clients decide from this whether a call was a lookup or an action."""
    from aw_mcp.server import mcp

    tools = asyncio.run(mcp.list_tools())
    assert tools
    assert [
        t.name for t in tools if not (t.annotations and t.annotations.readOnlyHint)
    ] == []
