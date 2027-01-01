"""Data models for ActivityWatch events and responses."""

from dataclasses import dataclass
from datetime import datetime


@dataclass
class WindowEvent:
    timestamp: datetime
    duration: float
    app: str
    title: str


@dataclass
class AfkEvent:
    timestamp: datetime
    duration: float
    status: str  # "afk" or "not-afk"


@dataclass(frozen=True)
class CanonicalEvent:
    """Privacy-safe subset of an ActivityWatch canonical event."""

    timestamp: datetime
    duration: float
    app: str
    category: tuple[str, ...] = ()


@dataclass(frozen=True)
class BehavioralSummary:
    """Five behavioral signals plus local query provenance."""

    current_task: str
    recent_focus_seconds: float
    work_session_seconds: float
    context_switches_per_hour: float
    primary_tool: str
    window_start: datetime
    window_end: datetime
    observed_active_seconds: float
    quality_flags: tuple[str, ...] = ()


@dataclass
class CurrentActivity:
    app: str
    title: str
    afk_status: str
    since_timestamp: str
    since_seconds_ago: float
    # False when the watcher has stopped: the values are then the last known ones.
    is_current: bool = True
    last_seen_seconds_ago: float | None = None


@dataclass
class AppUsage:
    app: str
    seconds: float
    percentage: float


@dataclass
class ActivitySummary:
    total_seconds: float
    apps: list[AppUsage]
    afk_seconds: float
    active_seconds: float
    unknown_seconds: float = 0.0


@dataclass
class TimelineEvent:
    timestamp: str
    duration: float
    app: str
    title: str


@dataclass
class Timeline:
    events: list[TimelineEvent]
    total_seconds: float


@dataclass
class AfkStatus:
    status: str
    duration_seconds: float
    since_timestamp: str
    # False when the watcher has stopped: the values are then the last known ones.
    is_current: bool = True
    last_seen_seconds_ago: float | None = None


@dataclass(frozen=True)
class ScreenRegion:
    x: float
    y: float
    width: float
    height: float
    label: str | None = None


@dataclass
class ScreenContextRef:
    capture_ids: list[str]
    capture_count: int
    earliest_capture: str
    latest_capture: str
    ocr_confidence_avg: float
    screen_regions: list[ScreenRegion]
    source: str


@dataclass
class ContentClassification:
    activity_category: str
    content_type: str
    topic_hints: list[str]
    classification_confidence: float
    classifier_version: str


@dataclass
class EnrichedWindowEvent:
    aw_event: TimelineEvent
    screen_context: ScreenContextRef | None
    content_classification: ContentClassification | None
    alignment_confidence: float


@dataclass
class EnrichedTimeline:
    events: list[EnrichedWindowEvent]
    total_seconds: float
