"""Privacy-preserving reduction of canonical ActivityWatch events."""

from collections import defaultdict
from datetime import datetime, timedelta

from .models import AfkEvent, BehavioralSummary, CanonicalEvent

_DISPLAY_WINDOW = timedelta(minutes=30)
_MAX_STALE = timedelta(minutes=5)
_MIN_ACTIVE_SECONDS = 5 * 60
_SESSION_BREAK_SECONDS = 5 * 60
_MERGE_GAP_SECONDS = 15
_PRIVATE_CATEGORIES = {"private", "sensitive"}


def _event_end(event: CanonicalEvent | AfkEvent) -> datetime:
    return event.timestamp + timedelta(seconds=max(event.duration, 0))


def _task_label(event: CanonicalEvent) -> str:
    category = tuple(part.strip() for part in event.category if part.strip())
    if category and not any(
        part.casefold() in _PRIVATE_CATEGORIES for part in category
    ):
        return "/".join(category)
    app = event.app.strip()
    return app if app and app.casefold() != "unknown" else "unknown"


def _clip_duration(event: CanonicalEvent, start: datetime, end: datetime) -> float:
    clipped_start = max(event.timestamp, start)
    clipped_end = min(_event_end(event), end)
    return max(0.0, (clipped_end - clipped_start).total_seconds())


def summarize_behavior(
    events: list[CanonicalEvent],
    afk_events: list[AfkEvent],
    now: datetime,
) -> BehavioralSummary | None:
    """Reduce canonical events to five signals, or fail closed on poor data."""
    if now.tzinfo is None or any(event.timestamp.tzinfo is None for event in events):
        return None
    if any(event.duration < 0 for event in events):
        return None

    window_start = now - _DISPLAY_WINDOW
    recent = [
        event
        for event in events
        if event.timestamp < now and _event_end(event) > window_start
    ]
    recent.sort(key=lambda event: event.timestamp)
    if not recent:
        return None

    durations = {
        id(event): _clip_duration(event, window_start, now) for event in recent
    }
    observed = sum(durations.values())
    if observed < _MIN_ACTIVE_SECONDS:
        return None

    unknown = sum(
        durations[id(event)]
        for event in recent
        if not event.app.strip() or event.app.casefold() == "unknown"
    )
    if unknown / observed > 0.5:
        return None

    latest_afk = max(afk_events, key=lambda event: event.timestamp, default=None)
    machine_is_afk = latest_afk is not None and latest_afk.status == "afk"
    newest = max(recent, key=_event_end)
    if not machine_is_afk and now - _event_end(newest) > _MAX_STALE:
        return None

    current = max(recent, key=_event_end)
    current_task = _task_label(current)

    focus_seconds = durations[id(current)]
    focus_start = max(current.timestamp, window_start)
    for event in reversed(recent[: recent.index(current)]):
        gap = (focus_start - _event_end(event)).total_seconds()
        if _task_label(event) != current_task or gap > _MERGE_GAP_SECONDS:
            break
        focus_seconds += durations[id(event)]
        focus_start = max(event.timestamp, window_start)

    labels = [_task_label(event) for event in recent]
    known_labels = [label for label in labels if label != "unknown"]
    switches = sum(
        previous != current
        for previous, current in zip(known_labels, known_labels[1:], strict=False)
    )

    app_seconds: dict[str, float] = defaultdict(float)
    for event in recent:
        if event.app.strip() and event.app.casefold() != "unknown":
            app_seconds[event.app] += durations[id(event)]
    primary_tool = (
        max(app_seconds.items(), key=lambda item: item[1])[0]
        if app_seconds
        else "unknown"
    )

    long_afk = [
        event
        for event in afk_events
        if event.status == "afk" and event.duration >= _SESSION_BREAK_SECONDS
    ]
    session_start = (
        _event_end(max(long_afk, key=_event_end)) if long_afk else window_start
    )
    session_seconds = sum(
        _clip_duration(event, session_start, now)
        for event in events
        if _event_end(event) > session_start and event.timestamp < now
    )

    return BehavioralSummary(
        current_task=current_task,
        recent_focus_seconds=round(focus_seconds, 1),
        work_session_seconds=round(session_seconds, 1),
        context_switches_per_hour=round(switches * 3600 / observed, 1),
        primary_tool=primary_tool,
        window_start=window_start,
        window_end=now,
        observed_active_seconds=round(observed, 1),
    )
