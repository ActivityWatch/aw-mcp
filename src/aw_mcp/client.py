"""httpx client wrapping the ActivityWatch REST API."""

import ipaddress
import json
import logging
import os
import re
from bisect import bisect_right
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from aw_client.classes import default_classes
from aw_client.queries import (
    DesktopQueryParams,
    browser_appnames,
    canonicalEvents,
)
from aw_core.models import Event
from aw_transform import filter_period_intersect, period_union, union_no_overlap

from .models import (
    ActivitySummary,
    AfkEvent,
    AfkStatus,
    AppUsage,
    CanonicalEvent,
    CurrentActivity,
    Timeline,
    TimelineEvent,
    WindowEvent,
)

_DURATION_SUFFIXES = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
}

logger = logging.getLogger(__name__)

# The AFK watcher ends a "not-afk" event at the last key press or mouse move, up to
# three minutes back by default, so allow more than that before calling data old.
_CURRENT_WITHIN_SECONDS = 300
_MAX_TIMELINE_EVENTS = 10000
_TIMEOUT_SECONDS = 30.0


def _is_this_computer(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return host.lower() == "localhost"


class MissingBucketError(ValueError):
    """The server has no bucket with the expected name."""


def _escape_semicolons(regex: str) -> str:
    """Rewrite every ``;`` in ``regex`` as ``\\x3b`` so AQL does not split on it."""
    out: list[str] = []
    i = 0
    while i < len(regex):
        ch = regex[i]
        if ch == "\\" and i + 1 < len(regex):
            nxt = regex[i + 1]
            out.append("\\x3b" if nxt == ";" else ch + nxt)
            i += 2
            continue
        out.append("\\x3b" if ch == ";" else ch)
        i += 1
    return "".join(out)


def _aql_safe_rule(rule: Any) -> Any:
    """Rewrite a category rule regex so it survives aw-server's AQL parser unchanged."""
    if not (isinstance(rule, list) and len(rule) >= 2 and isinstance(rule[1], dict)):
        return rule
    regex = rule[1].get("regex")
    if not isinstance(regex, str):
        return rule
    regex = _escape_semicolons(regex)
    if regex.endswith("\\"):
        regex += "(?:)"
    if regex == rule[1]["regex"]:
        return rule
    return [rule[0], {**rule[1], "regex": regex}, *rule[2:]]


def _aql_unsendable_name(rule: Any) -> bool:
    """Whether ``rule``'s category name has a trailing backslash that would unclose an AQL string."""
    name = rule[0] if isinstance(rule, list) and rule else None
    if not isinstance(name, list):
        return False
    return any(isinstance(part, str) and part.endswith("\\") for part in name)


def _aql_category_rules(rules: list[list[Any]]) -> str:
    """Render category rules as an AQL literal with literal Unicode (ensure_ascii=False).

    aw-client's canonicalEvents() uses json.dumps(..., ensure_ascii=True), which emits
    \\uXXXX escapes that AQL does not decode (fixed upstream in aw-client#161, unreleased).
    """
    safe_rules: list[Any] = []
    for rule in rules:
        safe = _aql_safe_rule(rule)
        if ";" in json.dumps(safe, ensure_ascii=False) or _aql_unsendable_name(safe):
            logger.warning(
                "Skipping category rule %r: ';' or trailing '\\' in name cannot be sent in AQL",
                rule[0] if isinstance(rule, list) and rule else rule,
            )
            continue
        safe_rules.append(safe)
    return re.sub(r"\\\\", r"\\", json.dumps(safe_rules, ensure_ascii=False))


def _parse_since(since: str, now: datetime | None = None) -> datetime:
    """Parse a relative duration string ('2h', '30m') or ISO 8601 datetime."""
    since = since.strip()
    for suffix, multiplier in _DURATION_SUFFIXES.items():
        if since.endswith(suffix):
            try:
                value = float(since[: -len(suffix)])
                return (now or datetime.now(UTC)) - timedelta(
                    seconds=value * multiplier
                )
            except (ValueError, OverflowError):
                break
    # Try ISO 8601
    try:
        dt = datetime.fromisoformat(since)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError as e:
        raise ValueError(
            f"Invalid 'since' value: {since!r}. "
            "Use a relative duration (e.g. '2h', '30m', '1d') or ISO 8601 datetime."
        ) from e


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _clip_events(raw_events: list[dict], start: datetime, end: datetime) -> list[Event]:
    """REST selects overlapping events but does not trim their durations."""
    if start >= end:
        raise ValueError("start must be before end")
    clipped = []
    for raw in raw_events:
        event = Event(**raw)
        clipped_start = max(start, event.timestamp)
        clipped_end = min(end, event.timestamp + event.duration)
        if clipped_start < clipped_end:
            clipped.append(
                Event(
                    timestamp=clipped_start,
                    duration=clipped_end - clipped_start,
                    data=event.data,
                )
            )
    return clipped


def _seconds(events: list[Event]) -> float:
    return sum(event.duration.total_seconds() for event in events)


def _coverage(events: list[Event]) -> list[Event]:
    """The time ``events`` cover, sorted and disjoint.

    Copies first: period_union() empties the data of the events it is given.
    """
    return period_union(
        [Event(timestamp=e.timestamp, duration=e.duration) for e in events], []
    )


def _covered_seconds(events: list[Event], coverage: list[Event]) -> float:
    """Count coverage per raw event, including overlapping window records.

    Coverage must be sorted and disjoint. Prefix durations avoid rescanning
    every coverage interval for every window record.
    """
    starts = [event.timestamp for event in coverage]
    prefix = [0.0]
    for event in coverage:
        prefix.append(prefix[-1] + event.duration.total_seconds())

    def covered_until(timestamp: datetime) -> float:
        index = bisect_right(starts, timestamp) - 1
        if index < 0:
            return 0.0
        return prefix[index] + min(
            (timestamp - starts[index]).total_seconds(),
            coverage[index].duration.total_seconds(),
        )

    return sum(
        covered_until(event.timestamp + event.duration) - covered_until(event.timestamp)
        for event in events
    )


def _last_seen_seconds(raw: dict, now: datetime) -> float:
    """Seconds since the watcher last extended this event."""
    end = datetime.fromisoformat(raw["timestamp"]) + timedelta(seconds=raw["duration"])
    return max(0.0, (now - end).total_seconds())


def _parse_window_event(raw: dict) -> WindowEvent:
    return WindowEvent(
        timestamp=datetime.fromisoformat(raw["timestamp"]),
        duration=raw["duration"],
        app=raw["data"].get("app", "unknown"),
        title=raw["data"].get("title", ""),
    )


def _parse_afk_event(raw: dict) -> AfkEvent:
    return AfkEvent(
        timestamp=datetime.fromisoformat(raw["timestamp"]),
        duration=raw["duration"],
        status=raw["data"].get("status", "unknown"),
    )


def _parse_canonical_event(raw: dict) -> CanonicalEvent:
    data = raw.get("data", raw)
    category = data.get("$category", raw.get("$category", []))
    if isinstance(category, str):
        category = [category]
    if not isinstance(category, list):
        raise ValueError("canonical event category must be a list or string")
    return CanonicalEvent(
        timestamp=datetime.fromisoformat(raw["timestamp"]),
        duration=float(raw["duration"]),
        app=str(data.get("app", "unknown")),
        category=tuple(str(part) for part in category),
    )


def _bucket_computer(bucket: dict) -> str | None:
    """The computer a bucket belongs to, if its watcher recorded it."""
    hostname = bucket.get("hostname")
    return hostname if hostname not in (None, "", "unknown") else None


# The extension writes ``aw-watcher-web-<browser>_<hostname>``. The browser is
# only the letters before the first ``_``: a hostname such as ``knowledge-pc``
# contains ``edge``, and aw-client 0.5.15's ``browsersWithBuckets`` would pair
# that computer's Chrome bucket with Edge.
_WATCHER_BROWSER = re.compile(r"^aw-watcher-web-([a-z]+)$")


def _browser_of_bucket(bucket_id: str) -> str | None:
    """Known browser named by the watcher id, ignoring the hostname suffix."""
    watcher = bucket_id.split("-synced-from-", 1)[0].split("_", 1)[0]
    match = _WATCHER_BROWSER.fullmatch(watcher)
    if match is None or match.group(1) not in browser_appnames:
        return None
    return match.group(1)


def _buckets_by_browser(bucket_ids: list[str]) -> list[tuple[str, list[str]]]:
    """Every bucket of each known browser, in the order ``bucket_ids`` are given.

    Where two buckets of one browser cover the same time, the earlier one wins,
    as on the Activity page. A second bucket still counts where the first is quiet.
    """
    grouped: dict[str, list[str]] = {}
    for bucket_id in bucket_ids:
        name = _browser_of_bucket(bucket_id)
        if name is not None:
            grouped.setdefault(name, []).append(bucket_id)
    return [(name, grouped[name]) for name in browser_appnames if name in grouped]


def _audible_not_afk_aql(bucket_ids: list[str]) -> str:
    """AQL that unions audible time in the front browser into ``not_afk``.

    Released aw-client (0.5.15) does this inside ``canonicalEvents``, but pairs
    buckets by a substring of the whole id and keeps only the first. This is the
    same pairing as ``_buckets_by_browser``.
    """
    lines: list[str] = []
    for browser, buckets in _buckets_by_browser(bucket_ids):
        var = f"sound_{browser}"
        quoted = [bucket.replace('"', '\\"') for bucket in buckets]
        lines.append(f'{var} = flood(query_bucket("{quoted[0]}"));')
        for bucket in quoted[1:]:
            lines.append(
                f'{var} = union_no_overlap({var}, flood(query_bucket("{bucket}")));'
            )
        names = json.dumps(browser_appnames[browser])
        lines.append(
            f"{var} = filter_period_intersect({var}, "
            f'filter_keyvals(events, "app", {names}));'
        )
        lines.append(f'{var} = filter_keyvals({var}, "audible", [true]);')
        lines.append(f"not_afk = period_union(not_afk, {var});")
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


class ActivityWatchClient:
    def __init__(self, host: str | None = None, port: int | None = None) -> None:
        self.host = host or os.environ.get("AW_HOST", "127.0.0.1")
        self.port = port or int(os.environ.get("AW_PORT", "5600"))
        self.base_url = f"http://{self.host}:{self.port}/api/0"
        self._hostname: str | None = os.environ.get("AW_HOSTNAME")
        # Never send a request for this computer's own data through HTTP_PROXY.
        self._client = httpx.Client(
            timeout=httpx.Timeout(_TIMEOUT_SECONDS, connect=5.0),
            trust_env=not _is_this_computer(self.host),
        )

    def _connection_error(self, error: httpx.TransportError) -> ConnectionError:
        address = f"{self.host}:{self.port}"
        if not isinstance(error, httpx.ConnectError | httpx.ConnectTimeout):
            return ConnectionError(
                f"ActivityWatch at {address} did not answer within "
                f"{_TIMEOUT_SECONDS:.0f} seconds. It may be busy: try again, or "
                "ask for a shorter time range if you gave one."
            )
        return ConnectionError(
            f"ActivityWatch server not reachable at {address}. "
            "Is ActivityWatch running?"
        )

    def _get(self, path: str, **params) -> list[dict]:
        try:
            resp = self._client.get(f"{self.base_url}{path}", params=params)
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else [data]
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            raise self._connection_error(e) from e

    def _get_obj(self, path: str, **params) -> dict:
        try:
            resp = self._client.get(f"{self.base_url}{path}", params=params)
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            raise self._connection_error(e) from e

    def _post_query(self, query: str, start: datetime, end: datetime) -> list:
        if start.tzinfo is None or end.tzinfo is None:
            raise ValueError("start/end must be timezone-aware")
        payload = {
            "timeperiods": [f"{start.isoformat()}/{end.isoformat()}"],
            "query": query.splitlines(),
        }
        try:
            response = self._client.post(f"{self.base_url}/query/", json=payload)
            response.raise_for_status()
            data = response.json()
            return data if isinstance(data, list) else []
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            raise self._connection_error(e) from e

    def hostname(self) -> str:
        if self._hostname is None:
            info = self._get_obj("/info")
            self._hostname = info["hostname"]
        return self._hostname

    def _window_bucket(self) -> str:
        return f"aw-watcher-window_{self.hostname()}"

    def _afk_bucket(self) -> str:
        return f"aw-watcher-afk_{self.hostname()}"

    def _bucket_events(self, bucket: str, **params) -> list[dict]:
        try:
            return self._get(f"/buckets/{bucket}/events", **params)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            raise MissingBucketError(
                f"ActivityWatch has no bucket '{bucket}'. Is that watcher running? "
                "If it runs under another hostname, set AW_HOSTNAME to that name."
            ) from exc

    def _afk_bucket_events(self, **params) -> list[dict]:
        """AFK events, or none when no AFK watcher has ever run here."""
        try:
            return self._bucket_events(self._afk_bucket(), **params)
        except MissingBucketError:
            return []

    def _browser_buckets(self, hostname: str) -> list[str]:
        """Browser buckets whose sound counts as activity on ``hostname``.

        Older browser extensions did not know the computer's name. Their buckets
        are used only if this is the one computer on the server and has no other
        browser bucket; else the sound could come from another computer.
        """
        buckets = self._get_obj("/buckets/")
        browsers = {
            bucket_id: _bucket_computer(bucket)
            for bucket_id, bucket in buckets.items()
            if bucket.get("type") == "web.tab.current"
        }
        own = [bucket_id for bucket_id, name in browsers.items() if name == hostname]
        computers = {_bucket_computer(bucket) for bucket in buckets.values()} - {None}
        if not own and computers == {hostname}:
            own = [bucket_id for bucket_id, name in browsers.items() if name is None]
        return sorted(own)

    def _always_active_pattern(self) -> str | None:
        """Apps and titles that always count as activity, from the web UI's settings."""
        try:
            pattern = self._get("/settings/always_active_pattern")[0]
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            return None
        except IndexError:
            return None
        if pattern is None or pattern == "":
            return None
        # Older versions of the web UI stored a pattern like `2048` as a number.
        text = pattern if isinstance(pattern, str) else json.dumps(pattern)
        try:
            re.compile(text)
        except re.error:
            logger.warning("Ignoring the always active pattern: not a valid regex")
            return None
        return text

    def _active_without_keyboard(
        self, window_events: list[Event], start: datetime, end: datetime
    ) -> list[Event]:
        """Time the Activity page counts as active although nobody typed.

        That is sound in a tab of the browser in front, and apps or titles that
        match the always active pattern.
        """
        found: list[Event] = []
        params = {"start": start.isoformat(), "end": end.isoformat()}
        for browser, buckets in _buckets_by_browser(
            self._browser_buckets(self.hostname())
        ):
            in_front = [
                event
                for event in window_events
                if event.data.get("app") in browser_appnames[browser]
            ]
            if not in_front:
                continue
            merged: list[Event] = []
            for bucket in buckets:
                tabs = _clip_events(self._bucket_events(bucket, **params), start, end)
                if not merged:
                    merged = tabs
                    continue
                merged = union_no_overlap(
                    sorted(merged, key=lambda event: event.timestamp),
                    sorted(tabs, key=lambda event: event.timestamp),
                )
            sound = [tab for tab in merged if tab.data.get("audible") is True]
            found += filter_period_intersect(_coverage(sound), _coverage(in_front))
        if pattern := self._always_active_pattern():
            found += [
                event
                for event in window_events
                if any(
                    re.search(pattern, str(event.data.get(key, "")))
                    for key in ("app", "title")
                )
            ]
        return _coverage(found)

    def get_current_activity(self) -> CurrentActivity:
        now = datetime.now(UTC)
        window_events = self._bucket_events(self._window_bucket(), limit=1)
        afk_events = self._afk_bucket_events(limit=1)

        if not window_events:
            return CurrentActivity(
                app="unknown",
                title="",
                afk_status="unknown",
                since_timestamp=now.isoformat(),
                since_seconds_ago=0,
                is_current=False,
            )

        w = _parse_window_event(window_events[0])
        afk_status = "unknown"
        # An old AFK record says nothing about now.
        if afk_events and _last_seen_seconds(afk_events[0], now) <= (
            _CURRENT_WITHIN_SECONDS
        ):
            afk_status = afk_events[0]["data"].get("status", "unknown")

        since_ago = (now - w.timestamp).total_seconds()
        last_seen = _last_seen_seconds(window_events[0], now)
        return CurrentActivity(
            app=w.app,
            title=w.title,
            afk_status=afk_status,
            since_timestamp=w.timestamp.isoformat(),
            since_seconds_ago=round(since_ago, 1),
            is_current=last_seen <= _CURRENT_WITHIN_SECONDS,
            last_seen_seconds_ago=round(last_seen, 1),
        )

    def get_activity_summary(self, since: str = "2h") -> ActivitySummary:
        end = datetime.now(UTC)
        start = _parse_since(since, now=end)
        if start >= end:
            raise ValueError("since must be before the current time")
        # No limit: the server returns the newest events first, so a limit would
        # leave the oldest hours out of the totals without a word.
        params = {"start": start.isoformat(), "end": end.isoformat()}
        window_events = _clip_events(
            self._bucket_events(self._window_bucket(), **params), start, end
        )
        afk_events = _clip_events(self._afk_bucket_events(**params), start, end)

        app_seconds: dict[str, float] = {}
        for event in window_events:
            app = event.data.get("app", "unknown")
            app_seconds[app] = app_seconds.get(app, 0) + event.duration.total_seconds()
        total = _seconds(window_events)

        # Union duplicate coverage before intersecting it with observed windows.
        active_events = [e for e in afk_events if e.data.get("status") == "not-afk"]
        idle_events = [e for e in afk_events if e.data.get("status") == "afk"]
        active_coverage = period_union(active_events, [])
        idle_coverage = period_union(idle_events, [])
        # Sound or an always active app settles it: that time is active, whatever
        # the keyboard says.
        settled = self._active_without_keyboard(window_events, start, end)
        idle_seconds_settled = _covered_seconds(
            window_events, filter_period_intersect(idle_coverage, settled)
        )
        conflicts = filter_period_intersect(active_coverage, idle_coverage)
        conflict_seconds = _covered_seconds(window_events, conflicts)
        conflict_seconds -= _covered_seconds(
            window_events, filter_period_intersect(conflicts, settled)
        )
        active_seconds = _covered_seconds(
            window_events, period_union(active_coverage, settled)
        )
        afk_seconds = _covered_seconds(window_events, idle_coverage)
        afk_seconds -= idle_seconds_settled
        # Contradictory states are unknown, not counted as both active and idle.
        active_seconds -= conflict_seconds
        afk_seconds -= conflict_seconds
        unknown_seconds = total - active_seconds - afk_seconds

        apps = [
            AppUsage(
                app=app,
                seconds=round(secs, 1),
                percentage=round(100 * secs / total, 1) if total > 0 else 0,
            )
            for app, secs in sorted(app_seconds.items(), key=lambda x: -x[1])
        ]

        return ActivitySummary(
            total_seconds=round(total, 1),
            apps=apps,
            afk_seconds=round(afk_seconds, 1),
            active_seconds=round(active_seconds, 1),
            unknown_seconds=round(unknown_seconds, 1),
        )

    def get_timeline(self, start: str, end: str) -> Timeline:
        start_dt = _parse_timestamp(start)
        end_dt = _parse_timestamp(end)
        if start_dt >= end_dt:
            raise ValueError("start must be before end")
        raw_events = self._bucket_events(
            self._window_bucket(),
            start=start_dt.isoformat(),
            end=end_dt.isoformat(),
            limit=_MAX_TIMELINE_EVENTS + 1,
        )
        if len(raw_events) > _MAX_TIMELINE_EVENTS:
            raise ValueError(
                f"More than {_MAX_TIMELINE_EVENTS} events between start and end. Ask "
                "for a shorter range, or use get_activity_summary for totals."
            )
        window_events = _clip_events(raw_events, start_dt, end_dt)

        events = [
            TimelineEvent(
                timestamp=event.timestamp.isoformat(),
                duration=event.duration.total_seconds(),
                app=event.data.get("app", "unknown"),
                title=event.data.get("title", ""),
            )
            for event in sorted(window_events, key=lambda event: event.timestamp)
        ]
        total = sum(e.duration for e in events)
        return Timeline(events=events, total_seconds=round(total, 1))

    def get_canonical_events(
        self,
        start: datetime,
        end: datetime,
        hostname: str | None = None,
    ) -> list[CanonicalEvent]:
        """Return categorized events using aw-client's canonical AQL builder."""
        hostname = hostname or self.hostname()
        try:
            raw_classes = self._get("/settings/classes")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            raw_classes = []
        classes = [
            [list(item["name"]), item["rule"]]
            for item in raw_classes
            if item is not None
        ] or [[list(name), rule] for name, rule in default_classes]
        bid_window = f"aw-watcher-window_{hostname}"
        bid_afk = f"aw-watcher-afk_{hostname}"
        # Pass the rules through so canonicalEvents() does not fetch server settings
        # itself (aw-client >= 0.5.15 calls get_classes() for any falsy classes), then
        # swap its ensure_ascii=True encoding for our own literal-Unicode rendering.
        # Do not pass bid_browsers. aw-client 0.5.15 pairs them with
        # browsersWithBuckets, which matches the hostname and keeps one bucket.
        browser_buckets = self._browser_buckets(hostname)
        query = canonicalEvents(
            DesktopQueryParams(
                bid_window=bid_window,
                bid_afk=bid_afk,
                classes=classes,
            )
        )
        # find_bucket() substring-matches (host "A" would read "AB"'s bucket); pin exact ids.
        for bucket in (bid_window, bid_afk):
            query = query.replace(f'find_bucket("{bucket}")', f'"{bucket}"')
        if "find_bucket(" in query:
            raise RuntimeError("canonicalEvents emitted an unpinned find_bucket()")
        afk_marker = "events = filter_period_intersect(events, not_afk);"
        before_afk = _audible_not_afk_aql(browser_buckets)
        if pattern := self._always_active_pattern():
            # Released aw-client versions have no parameter for this yet.
            # A trailing backslash would escape the closing quote, same as category rules.
            pattern_aql = _escape_semicolons(pattern)
            if pattern_aql.endswith("\\"):
                pattern_aql += "(?:)"
            pattern_aql = pattern_aql.replace('"', '\\"')
            before_afk += "".join(
                f'not_afk = period_union(not_afk, filter_keyvals_regex(events, "{key}", '
                f'"{pattern_aql}"));\n'
                for key in ("app", "title")
            )
        if before_afk:
            if query.count(afk_marker) != 1:
                raise RuntimeError("expected one AFK filter from canonicalEvents")
            query = query.replace(afk_marker, before_afk + afk_marker)
        rules_aql = _aql_category_rules(classes)
        categorize_marker = "events = categorize(events, "
        lines = query.splitlines()
        replaced = 0
        for index, line in enumerate(lines):
            if line.strip().startswith(categorize_marker):
                lines[index] = f"events = categorize(events, {rules_aql});"
                replaced += 1
        if replaced != 1:
            raise RuntimeError(
                f"expected one categorize() step from canonicalEvents, found {replaced}"
            )
        query = "\n".join(lines)
        result = self._post_query(
            f"{query}\nRETURN = events;",
            start,
            end,
        )
        if not result or not isinstance(result[0], list):
            raise ValueError("malformed canonical query result")
        return [_parse_canonical_event(event) for event in result[0]]

    def get_afk_events(self, start: datetime, end: datetime) -> list[AfkEvent]:
        """Return AFK intervals in chronological order for local reduction."""
        raw_events = self._get(
            f"/buckets/{self._afk_bucket()}/events",
            start=start.isoformat(),
            end=end.isoformat(),
        )
        return sorted(
            (_parse_afk_event(raw) for raw in raw_events),
            key=lambda event: event.timestamp,
        )

    def get_afk_status(self) -> AfkStatus:
        now = datetime.now(UTC)
        afk_events = self._afk_bucket_events(limit=1)

        if not afk_events:
            return AfkStatus(
                status="unknown",
                duration_seconds=0,
                since_timestamp="",
                is_current=False,
            )

        raw = afk_events[0]
        last_seen = _last_seen_seconds(raw, now)
        return AfkStatus(
            status=raw["data"].get("status", "unknown"),
            duration_seconds=round(raw["duration"], 1),
            since_timestamp=raw["timestamp"],
            is_current=last_seen <= _CURRENT_WITHIN_SECONDS,
            last_seen_seconds_ago=round(last_seen, 1),
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
