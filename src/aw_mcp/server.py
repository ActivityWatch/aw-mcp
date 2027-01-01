"""ActivityWatch MCP server."""

import dataclasses
import json
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .client import ActivityWatchClient
from .enrichment import (
    NullScreenContextProvider,
    ScreenContextProvider,
    enrich_timeline,
)

mcp = FastMCP("activitywatch")
# Lets clients list these calls as retrieved context (gptme/gptme#6450).
READ_ONLY = ToolAnnotations(readOnlyHint=True)
_client: ActivityWatchClient | None = None
_screen_context_provider: ScreenContextProvider | None = None


def _get_client() -> ActivityWatchClient:
    global _client
    if _client is None:
        _client = ActivityWatchClient()
    return _client


def _get_screen_context_provider() -> ScreenContextProvider:
    global _screen_context_provider
    if _screen_context_provider is None:
        _screen_context_provider = NullScreenContextProvider()
    return _screen_context_provider


def _to_dict(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    return obj


@mcp.tool(annotations=READ_ONLY)
def get_current_activity() -> str:
    """Get the most recent window event and AFK status from ActivityWatch.

    Returns the currently active application, window title, and whether
    the user is currently AFK (idle). If is_current is false, the watcher has
    stopped or the computer slept: app and title are then the last known ones,
    from last_seen_seconds_ago, not what the user is doing now.
    """
    try:
        result = _get_client().get_current_activity()
        return json.dumps(_to_dict(result), indent=2)
    except (ConnectionError, ValueError) as e:
        return json.dumps({"error": str(e)})


@mcp.tool(annotations=READ_ONLY)
def get_activity_summary(since: str = "2h") -> str:
    """Get aggregate time per application for a time window.

    Args:
        since: How far back to look. Use relative durations like '30m', '2h',
               '1d', or an ISO 8601 datetime string. Default: '2h'. A datetime
               without a UTC offset is read as UTC, so include the user's offset.

    Returns raw window/app time, active and idle time, and unknown seconds where
    AFK coverage is missing or conflicting. Sound in the browser in front, and
    apps the user marked as always active, count as active without typing.
    """
    try:
        result = _get_client().get_activity_summary(since=since)
        return json.dumps(_to_dict(result), indent=2)
    except (ConnectionError, ValueError) as e:
        return json.dumps({"error": str(e)})


@mcp.tool(annotations=READ_ONLY)
def get_timeline(start: str, end: str) -> str:
    """Get the raw window-event sequence clipped to a time window, in chronological order.

    Args:
        start: Start of the time window as ISO 8601 datetime with the user's UTC
               offset (e.g. '2026-07-24T10:00:00+02:00'). Without one it is read as UTC.
        end: End of the time window, in the same form.

    Returns ordered list of window events with app, title, timestamp, and duration.
    """
    try:
        result = _get_client().get_timeline(start=start, end=end)
        return json.dumps(_to_dict(result), indent=2)
    except (ConnectionError, ValueError) as e:
        return json.dumps({"error": str(e)})


@mcp.tool(annotations=READ_ONLY)
def get_enriched_timeline(
    start: str,
    end: str,
    min_alignment: float = 0.0,
    include_classification: bool = True,
) -> str:
    """Get AW window events enriched with screen-context metadata.

    start and end are ISO 8601 datetimes with the user's UTC offset (e.g.
    '2026-07-24T10:00:00+02:00'). Without one they are read as UTC.

    Returns EnrichedWindowEvent items containing the AW event, a
    ScreenContextRef (opaque capture IDs + aggregate stats only), optional
    derived content classification, and an explicit alignment confidence.

    Limitation: the default provider in this repository is a no-op placeholder.
    Native ScreenContext capture validation is deferred to a macOS or Windows host;
    this Linux package currently validates the join logic with a mock provider in tests.
    """
    try:
        if not 0.0 <= min_alignment <= 1.0:
            raise ValueError("min_alignment must be between 0.0 and 1.0")
        timeline = _get_client().get_timeline(start=start, end=end)
        result = enrich_timeline(
            timeline,
            _get_screen_context_provider(),
            min_alignment=min_alignment,
            include_classification=include_classification,
        )
        return json.dumps(_to_dict(result), indent=2)
    except (ConnectionError, ValueError) as e:
        return json.dumps({"error": str(e)})


@mcp.tool(annotations=READ_ONLY)
def get_afk_status() -> str:
    """Get the current AFK (idle) status and how long the user has been in that state.

    Returns the current status ('afk' or 'not-afk'), the duration in seconds,
    and the timestamp when this state began. If is_current is false, this is the
    last known status, from last_seen_seconds_ago, not the present one.
    """
    try:
        result = _get_client().get_afk_status()
        return json.dumps(_to_dict(result), indent=2)
    except (ConnectionError, ValueError) as e:
        return json.dumps({"error": str(e)})


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
