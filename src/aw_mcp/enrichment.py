"""Query-time ScreenContext enrichment for ActivityWatch timelines."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from .models import (
    ContentClassification,
    EnrichedTimeline,
    EnrichedWindowEvent,
    ScreenContextRef,
    ScreenRegion,
    Timeline,
    TimelineEvent,
)

_CLASSIFIER_VERSION = "mock-screencontext-v1"


def _parse_iso_datetime(value: str) -> datetime:
    normalized = value.replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


@dataclass(frozen=True)
class ScreenContextCapture:
    capture_id: str
    captured_at: datetime
    duration_seconds: float
    text: str
    ocr_confidence: float
    screen_region: ScreenRegion

    @property
    def end(self) -> datetime:
        return self.captured_at + timedelta(seconds=self.duration_seconds)


class ScreenContextProvider(Protocol):
    source_name: str

    def get_context_around(
        self,
        midpoint: datetime,
        candidate_window_seconds: float,
    ) -> list[ScreenContextCapture]: ...


class NullScreenContextProvider:
    """Default provider when no ScreenContext bridge is configured."""

    source_name = "screencontext"

    def get_context_around(
        self,
        midpoint: datetime,
        candidate_window_seconds: float,
    ) -> list[ScreenContextCapture]:
        return []


class MockScreenContextProvider:
    """Deterministic test provider for temporal alignment and privacy checks."""

    source_name = "screencontext-mock"

    def __init__(self, captures: list[ScreenContextCapture] | None = None) -> None:
        self._captures = list(captures or [])

    def get_context_around(
        self,
        midpoint: datetime,
        candidate_window_seconds: float,
    ) -> list[ScreenContextCapture]:
        half_window = timedelta(seconds=candidate_window_seconds / 2)
        window_start = midpoint - half_window
        window_end = midpoint + half_window
        return [
            capture
            for capture in self._captures
            if capture.captured_at < window_end and capture.end > window_start
        ]


def _candidate_window_seconds(event_duration: float) -> float:
    return max(60.0, event_duration * 1.1)


def _event_interval(event: TimelineEvent) -> tuple[datetime, datetime]:
    start = _parse_iso_datetime(event.timestamp)
    end = start + timedelta(seconds=event.duration)
    return start, end


def _overlap_seconds(
    start_a: datetime,
    end_a: datetime,
    start_b: datetime,
    end_b: datetime,
) -> float:
    overlap_start = max(start_a, start_b)
    overlap_end = min(end_a, end_b)
    return max(0.0, (overlap_end - overlap_start).total_seconds())


def _coverage_seconds(
    event_start: datetime,
    event_end: datetime,
    captures: list[ScreenContextCapture],
) -> float:
    if not captures:
        return 0.0

    intervals: list[tuple[datetime, datetime]] = []
    for capture in captures:
        overlap = _overlap_seconds(
            event_start,
            event_end,
            capture.captured_at,
            capture.end,
        )
        if overlap <= 0:
            continue
        intervals.append(
            (
                max(event_start, capture.captured_at),
                min(event_end, capture.end),
            )
        )

    if not intervals:
        return 0.0

    intervals.sort(key=lambda interval: interval[0])
    merged_start, merged_end = intervals[0]
    covered = 0.0
    for start, end in intervals[1:]:
        if start <= merged_end:
            merged_end = max(merged_end, end)
            continue
        covered += (merged_end - merged_start).total_seconds()
        merged_start, merged_end = start, end
    covered += (merged_end - merged_start).total_seconds()
    return covered


def _classify_texts(
    captures: list[ScreenContextCapture],
) -> ContentClassification | None:
    if not captures:
        return None

    combined = " ".join(capture.text.lower() for capture in captures)
    generic_hints: list[str] = []
    content_type = "other"
    activity_category = "uncategorized"

    keyword_map = (
        ("pytest", "testing"),
        ("traceback", "debugging"),
        ("exception", "debugging"),
        ("markdown", "documentation"),
        ("issue", "planning"),
        ("pull request", "review"),
        ("browser", "web"),
        ("terminal", "shell"),
    )

    for needle, hint in keyword_map:
        if needle in combined and hint not in generic_hints:
            generic_hints.append(hint)

    if any(token in combined for token in ("def ", "class ", "import ", "pytest")):
        content_type = "code"
        activity_category = "development"
    elif any(token in combined for token in ("traceback", "exception", "terminal")):
        content_type = "terminal"
        activity_category = "development"
    elif any(token in combined for token in ("markdown", "doc", "readme")):
        content_type = "document"
        activity_category = "documentation"
    elif any(
        token in combined for token in ("browser", "http", "issue", "pull request")
    ):
        content_type = "web-page"
        activity_category = "research"

    confidence = min(
        1.0,
        round(sum(capture.ocr_confidence for capture in captures) / len(captures), 3),
    )
    return ContentClassification(
        activity_category=activity_category,
        content_type=content_type,
        topic_hints=generic_hints[:5],
        classification_confidence=confidence,
        classifier_version=_CLASSIFIER_VERSION,
    )


def _build_screen_context_ref(
    captures: list[ScreenContextCapture],
    source_name: str,
) -> ScreenContextRef | None:
    if not captures:
        return None

    unique_regions = list(dict.fromkeys(capture.screen_region for capture in captures))
    earliest = min(capture.captured_at for capture in captures).isoformat()
    latest = max(capture.captured_at for capture in captures).isoformat()
    avg_confidence = round(
        sum(capture.ocr_confidence for capture in captures) / len(captures), 3
    )
    return ScreenContextRef(
        capture_ids=[capture.capture_id for capture in captures],
        capture_count=len(captures),
        earliest_capture=earliest,
        latest_capture=latest,
        ocr_confidence_avg=avg_confidence,
        screen_regions=unique_regions,
        source=source_name,
    )


def enrich_timeline(
    timeline: Timeline,
    provider: ScreenContextProvider,
    *,
    min_alignment: float = 0.0,
    include_classification: bool = True,
) -> EnrichedTimeline:
    if not 0.0 <= min_alignment <= 1.0:
        raise ValueError("min_alignment must be between 0.0 and 1.0")

    events: list[EnrichedWindowEvent] = []
    for event in timeline.events:
        event_start, event_end = _event_interval(event)
        midpoint = event_start + (event_end - event_start) / 2
        candidates = provider.get_context_around(
            midpoint=midpoint,
            candidate_window_seconds=_candidate_window_seconds(event.duration),
        )
        overlapping = [
            capture
            for capture in candidates
            if _overlap_seconds(
                event_start, event_end, capture.captured_at, capture.end
            )
            > 0
        ]
        coverage = _coverage_seconds(event_start, event_end, overlapping)
        alignment_confidence = (
            round(coverage / event.duration, 3) if event.duration > 0 else 0.0
        )
        if alignment_confidence < min_alignment:
            continue

        events.append(
            EnrichedWindowEvent(
                aw_event=event,
                screen_context=_build_screen_context_ref(
                    overlapping,
                    provider.source_name,
                ),
                content_classification=(
                    _classify_texts(overlapping) if include_classification else None
                ),
                alignment_confidence=alignment_confidence,
            )
        )

    return EnrichedTimeline(events=events, total_seconds=timeline.total_seconds)
