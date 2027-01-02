# aw-mcp

ActivityWatch MCP server — exposes structured time-tracking context from a local ActivityWatch instance to any MCP-compatible AI agent (Claude Desktop, Cursor, gptme).

## Tools

- `get_current_activity()` — most recent window event + AFK state
- `get_activity_summary(since=)` — aggregate app usage for a time window
- `get_timeline(start, end)` — ordered event sequence between two timestamps
- `get_enriched_timeline(start, end, min_alignment=0.0, include_classification=True)` —
  query-time ScreenContext enrichment that returns opaque capture references,
  derived classifications, and explicit alignment confidence without exposing raw OCR
- `get_afk_status()` — current idle state and duration

Summary and timeline events are clipped to the requested interval; naive ISO
timestamps are interpreted as UTC. Empty/reversed ranges and future summary
starts are rejected; explicit timeline endpoints may extend into the future.
Summary totals and per-app durations are raw window time and may sum overlapping
source records. Active and AFK time count only matching watcher coverage within
each clipped window event; missing, unrecognized, or contradictory coverage is
reported as `unknown_seconds`. As on the
Activity page, sound in a tab of the browser in front and the "always active"
pattern from the settings count as active time even if nobody types. A missing AFK bucket is unknown coverage; other
HTTP errors remain errors.

`get_current_activity` and `get_afk_status` set `is_current` to false when the
watcher has recorded nothing for five minutes, for example because it stopped or
the computer slept. The values are then the last known ones. A timeline of more
than 10,000 events is refused with a hint, never cut short; summaries always
cover the whole range. Requests to this
computer (`localhost` or a loopback address) ignore `HTTP_PROXY`.

## Behavioral summary library

The package also provides a local reduction API for local context consumers;
it is not an MCP tool. `ActivityWatchClient.get_canonical_events()` keeps only
event time, duration, app, and category, while `get_afk_events()` provides the
idle intervals. Category rules come from the configured server; missing, null or
empty settings use aw-client's built-in defaults. Other settings errors propagate.
`summarize_behavior()` reduces those inputs to current task,
recent focus time, work-session length, context-switch rate, and primary tool.

The reducer never returns window titles, URLs, or raw event text. It returns no
summary when the input is stale, sparse, malformed, or mostly unknown, so callers
can fail closed instead of injecting low-quality behavioral context.

## Setup

Requires Python 3.12+, `uv`, and a running ActivityWatch server at
`http://127.0.0.1:5600` (default), with window and AFK watchers collecting data.

**First-release candidate:** `aw-mcp` is not yet published to PyPI. Until the
first release is published and verified, install from an authorized checkout
of this source. `pip install aw-mcp` / `uv tool install aw-mcp` are not yet
a supported installation path for this implementation.

From an existing checkout, install using its absolute package path:

```bash
uv tool install /absolute/path/to/aw-mcp
uv tool dir --bin
```

The package requires MCP SDK 1.x because its `FastMCP` API is incompatible
with SDK 2.x; the dependency metadata enforces this bound.

The second command prints the executable directory. Use the absolute path to
`aw-mcp` in that directory (`aw-mcp.exe` on Windows) in your MCP client config.
This avoids depending on the client's working directory or GUI `PATH`.
`aw-mcp` starts a stdio MCP server; it is not a CLI with a `--help` option.

For development in the repository, run the module without installing a tool:

```bash
uv run --project /absolute/path/to/aw-mcp python3 -m aw_mcp.server
```

### Claude Desktop

```json
{
  "mcpServers": {
    "activitywatch": {
      "command": "/absolute/path/to/tool-bin/aw-mcp"
    }
  }
}
```

Replace the command with the installed executable path, then restart Claude
Desktop. Verify that it discovers all five tools and can call `get_afk_status`
against your running ActivityWatch instance. Other MCP clients can launch the
same executable as a stdio MCP server; use the client's own configuration
interface to set the command. Report issues at
[ActivityWatch/aw-mcp](https://github.com/ActivityWatch/aw-mcp/issues).

## Privacy

The server reads ActivityWatch over HTTP and returns tool results to the MCP
client over stdio. Local storage is **not** a guarantee that data stays local:
the client may send those results to its model provider. Current activity and
timeline tools include window titles, which can contain sensitive text or URLs.
The enriched timeline retains those underlying window events; only its OCR
metadata boundary excludes raw OCR text. Connect only to clients and model
providers you trust with that data.

## Configuration

| Env var | Default | Description |
|---------|---------|-------------|
| `AW_HOST` | `127.0.0.1` | ActivityWatch server host |
| `AW_PORT` | `5600` | ActivityWatch server port |
| `AW_HOSTNAME` | auto-detected | Bucket hostname suffix |

## ScreenContext enrichment

`get_enriched_timeline` is additive on top of `get_timeline`: it joins AW window
events with ScreenContext-style OCR capture metadata at query time and returns
only opaque capture IDs, aggregate OCR stats, screen regions, and derived
classification labels. Raw OCR text does **not** leave the enrichment boundary.

The default ScreenContext provider is a no-op placeholder, so installing the
package does not enable screen capture or OCR enrichment. This repository
validates the enrichment layer with a deterministic mock OCR provider in tests.
Native ScreenContext capture validation still needs a macOS or Windows host.
The included tests cover alignment math and the OCR privacy boundary.

## Development

```bash
uv run --extra test pytest tests -v -k "not test_live_"
uv build --out-dir dist
```

Tests named `test_live_*` query a running ActivityWatch server and are excluded
from the deterministic CI suite. Run them only against an instance whose data
you intend to expose to the test process.

## License

MIT; see [LICENSE](LICENSE).
