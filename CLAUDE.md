# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Run all tests
pytest

# Run a single test file
pytest tests/test_slack_app.py

# Run a single test
pytest tests/test_slack_app.py::TestSlackApp::test_successful_message_flow

# Type checking
ty check src/

# Run the bot locally via Docker
docker compose up -d --build

# Restart after code changes
docker compose up -d --build

# View logs
docker compose logs -f claudebot
```

## Architecture

**Async Slack bot** using `slack-bolt` with per-thread Claude conversation sessions managed via the Claude Agent SDK.

### Message Flow

```
Slack Event (mention or DM)
  → slack_app._handle_message()
  → Three-tier auth check (is_superuser → is_authorized → everyone)
  → If not authorized: rate limit check
  → ClaudeManager.send_message(thread_ts, text, model, mcp_server_names, disallowed_tools)
      (under the session lock: evict + recreate the session if its tier differs from the caller's)
  → Response split at 3900 chars → Slack reply
```

**Progress and replies:** the reply is always a new message, because Slack doesn't notify on edits. While Claude works, `src/slack_progress.py` shows Slack's "is working on your request..." status. In DMs it also streams a list of steps (`chat.startStream`), with titles made from tool names only, never inputs. Short remarks Claude makes between tool calls go in that list instead of the reply; longer ones, and all remarks in channels, stay in the reply. Slack errors here never affect the turn. To turn the list off, pass `show_steps=False` in `slack_app.py`.

**Refused requests:** the CLI reports an API failure as ordinary reply text. `invalid_request` (e.g. too large) is raised as `ClaudeRequestError`, so it is logged as failed and the user gets a clear message.

### Tiered Access Model

Three tiers, determined by `SUPERUSER_IDS` and `AUTHORIZED_USER_IDS` env vars. Nobody is rejected outright.

| Tier | Model | MCP Servers | Blocked Tools | Rate Limited |
|---|---|---|---|---|
| Superuser | opus | sonos + homekit + gmail + calendar + scheduler + flights + flight_watch + seats_aero + stocks + web_search + shopping_list + webull + self_review + image_search | None | No |
| Authorized | sonnet | sonos + homekit + flights + flight_watch + scheduler + stocks + web_search + shopping_list | Bash, Read, Edit, Write, Glob, Grep | No |
| Everyone else | haiku | stocks + web_search | Bash, Read, Edit, Write, Glob, Grep | Yes |

The per-tier server sets (`AUTHORIZED_MCP_SERVERS`, `EVERYONE_MCP_SERVERS`) and `FILESYSTEM_TOOLS` live in `src/authorized_users.py` and are shared by Slack and the scheduler. Superusers get every registered server. Authorized users also get `google_flights` and `memory` (per-user proxy).

Every server a tier allows stays connected for the whole session. Tool search (`ENABLE_TOOL_SEARCH`) defers the tool schemas so requests stay small; there is no per-message keyword routing.

**Security:** Non-superuser tiers have filesystem tools blocked to prevent capability discovery (e.g., reading source code to find that Gmail MCP exists); this also applies to scheduled tasks owned by non-superusers. When a session has fewer MCP servers than what's available globally, a generic system prompt instructs Claude not to mention or suggest unavailable capabilities. Session eviction prevents a lower-tier user from inheriting a higher-tier session in the same thread. Absolute image paths in a reply are only opened and uploaded to Slack for superusers (Playwright screenshots); other tiers see the path as text.

### Per-Thread Sessions

Claude sessions are keyed by Slack `thread_ts`, not by user. The same thread shares a single Claude conversation context. Sessions are auto-evicted after `SESSION_TTL_SECONDS` (default 1 hour) by a background cleanup loop. Each session has its own `asyncio.Lock` to prevent concurrent message handling. `send_message` checks the session's tier against the caller's under that lock and evicts/recreates on mismatch; every eviction (`remove_session`, TTL cleanup, error retry) takes the lock first, so it never tears down another user's in-flight turn, and it only unregisters the exact session it holds.

Tools that act for a user read `current_user_id()` (claude_client.py), which reports the user of the session's in-flight turn. Don't read the `_current_user_id` contextvar directly from tools: SDK tool handlers run in a task spawned at `connect()`, so they inherit the context of the session's first message.

### Automatic Memory Recall and Capture

`src/auto_memory.py` runs around `send_message` for users whose tier has the `memory` server (when `MEMORY_MCP_URL` is set). Both directions are scoped to the user's own tag and fail open: a memory outage never blocks a reply.

- **Recall:** once per user per session, the user's standing preferences and up to 5 other memories relevant to the message are prepended to it. Standing preferences are the memories tagged `preference` plus auto-captured ones that aren't plain notes (newest 50, up to 8000 characters); they are loaded whatever the message is about. The relevant memories leave out task logs in chats, but not in scheduled tasks. `memory_store` tags everything saved in an automated turn (no typed text: scheduled tasks and webhooks) `task-log`, unless it is tagged `preference`; older logs are recognized by `_LEGACY_TASK_LOG_TAGS`. `memory_search` and `memory_list` still return them. Slack recalls only in DMs, never in channels, so private memories can't surface in front of others. Scheduled tasks recall only if they have an owner and list `memory`. Recalled contents are never logged.
- **Capture:** only text the user typed in Slack (DMs and channels) is considered, never attachments, thread history, scheduled prompts or webhooks. The bot reply a message answers is passed along (last 4000 characters) only so that "yes" can be understood; facts in it are saved only if the user accepted them, and a reply to another user is never used. Text from successful turns goes into one queue per user on `ClaudeManager`, in typing order, and outlives session eviction. It is processed in the background once the user has been idle for 10 minutes across all threads, one capture per user at a time. A tool-less Haiku call (120s limit) picks out lasting facts about the user, including feedback on how the bot works, usually none, and skips anything they asked to forget. It sees their auto-captured memories plus a search for related ones as read-only context.
- **Failures and shutdown:** `capture()` returns whatever it couldn't save (all messages, or only the unsaved facts after a partial failure). That goes back to the front of the queue for up to 3 attempts in total, then is dropped with a warning. Shutdown runs pending captures first and waits up to 8 seconds. Memory contents and typed text are never logged by this code path.
- **Deletion rule:** captured memories are tagged `auto-captured`; `memory_store` strips that tag from explicit saves. Capture may delete only memories with that tag, and only when it stored a replacement and every extracted item was saved. Memories saved explicitly are never touched: a correction is stored alongside, and the recall block says the newer one wins.
- **`(user U…)` suffix:** the memory service deduplicates by content across all users, so captured content ends with the user's ID. Recall and extraction strip it.

### Docker Auth Proxy

In Docker, an nginx sidecar (`auth-proxy`) injects real credentials into outbound Anthropic API calls. The bot container only sees a dummy token and routes requests through `http://auth-proxy:8080`. Real tokens stay in `.env` on the host, never reaching the bot container.

Both containers use public DNS servers (`dns:` in `docker-compose.yml`), because Docker's default goes through the Mac, which can cache a false "no such name" for an hour after an internet outage. That is also why `host.docker.internal` needs its `extra_hosts` entry. `deploy.sh` only recreates the bot, so after changing `auth-proxy` settings run `docker compose up -d --no-deps auth-proxy`.

### MCP Integrations

When `ENABLE_MCP=true`, MCP servers are built once at startup and selectively injected into Claude sessions based on user tier. Available servers:

- **Sonos** — always loaded; controls Sonos speakers via configured IPs or network discovery
- **HomeKit** — always loaded; controls HomeKit devices via pairing data from a JSON file (or HomeClaw HTTP bridge if `HOMECLAW_MCP_URL` is set)
- **Gmail** — conditionally loaded when both `GMAIL_CREDENTIALS_FILE` and `GMAIL_TOKEN_FILE` are set; list, search, read, star/unstar, and mark-as-read (no send). Superuser-only. OAuth setup: `python scripts/gmail-auth.py`
- **Calendar** — conditionally loaded when both `GMAIL_CREDENTIALS_FILE` and `GMAIL_TOKEN_FILE` are set; uses the same Google OAuth2 credentials as Gmail with the calendar scope. Superuser-only. Tools: calendar_list_events, calendar_get_event, calendar_create_event, calendar_update_event, calendar_delete_event.
- **Scheduler** — conditionally loaded when `SCHEDULER_ENABLED=true`; manages autonomous background tasks (email digests, smart home routines, custom prompts) on cron schedules or polling intervals. Superuser and authorized tiers (non-superusers can only manage their own tasks). Tasks defined in `config/tasks.yaml`, state persisted in `data/scheduler_state.json`.
- **Self Review** — registered with the scheduler (`SCHEDULER_ENABLED=true`); read-only report on the bot's own activity (task outcomes and errors, stale tasks, message failures and plan-limit hits, the requester's own recent messages), built from the activity log. Superuser-only: the tool itself also checks `SUPERUSER_IDS` on every call. Tools: self_review_report.
- **Memory** — conditionally loaded when `MEMORY_MCP_URL` is set (docker-compose: `http://memory:8765/mcp`, the shared `mcp-memory-service` container). Sessions never reach that server directly: `src/mcp/memory_server.py` is an in-process proxy exposing `memory_store`, `memory_search`, `memory_list` and `memory_delete` (by hash). It scopes every call to the requesting user's tag (their Slack user ID, the existing tag convention): stores always add it and refuse tags that look like another user's ID; searches/lists always filter with it (`tag_match=all`); deletes only succeed for memories tagged to the requester. Scheduled tasks use their owner's scope; legacy ownerless tasks use the `scope-system` tag. Memories with no user tag are no longer reachable. Superuser and authorized tiers.
- **Flights** — conditionally loaded when `FLIGHTS_ENABLED=true`; subprocess stdio MCP server (`@privilegemendes/amadeus-mcp-server`) using the official Amadeus API. Available to superuser and authorized tiers (not free-tier users, since API calls have cost). Tools: search-flights, search-airports, flight-price-analysis, flight-inspiration, airport-routes, nearest-airports.
- **Flight Watch** — conditionally loaded when `FLIGHTS_ENABLED=true`; manages flight price watches with automatic periodic checks. Supports both route-based watches (origin/destination on flexible dates) and specific flight tracking by airline and flight number for booked itineraries. Superuser and authorized tiers. Tools: flight_watch_add, flight_watch_list, flight_watch_remove, flight_watch_record, flight_watch_history.
- **Seats Aero** — conditionally loaded when `SEATS_AERO_API_KEY` is set; searches award flight availability across 24 loyalty programs via the seats.aero Partner API. Independent of FLIGHTS_ENABLED. Superuser-only. Tools: award_search, award_trip_details.
- **Image Search** — conditionally loaded when `SERPAPI_API_KEY` is set; reverse image search with Google Lens via SerpApi. Needs a public image URL. Shares its monthly search quota with Google Flights. Superuser-only. Tools: reverse_image_search.
- **Playwright CLI** — available when `PLAYWRIGHT_ENABLED=true`; provides browser automation via `@playwright/cli` (invoked through Bash, not MCP). Superuser-only. Commands: `playwright-cli open`, `playwright-cli goto <url>`, `playwright-cli snapshot`, `playwright-cli click <ref>`, `playwright-cli screenshot`, `playwright-cli close`, etc. System prompt is injected when the env var is set.
- **Shopping List** — conditionally loaded when `SHOPPING_LIST_ENABLED=true`; manages a shared shopping list with JSON persistence and recipe storage. Available to superuser and authorized tiers. Tools: shopping_list_add, shopping_list_view, shopping_list_remove, shopping_list_check, shopping_list_uncheck, shopping_list_clear, recipe_save, recipe_list, recipe_view, recipe_delete.
- **Stocks** — conditionally loaded when `STOCKS_ENABLED=true`; provides real-time stock quotes, options chains, technical indicators, and short squeeze analysis via yfinance + FINRA + optional Finnhub. No required API key (Finnhub is optional via `FINNHUB_API_KEY` for cross-reference). Available to all tiers. Tools: stock_quote, options_expirations, options_chain, stock_technicals, short_interest, short_volume, squeeze_score, squeeze_screener.
- **Web Search** — conditionally loaded when `BRAVE_API_KEY` is set; web search via Brave Search API (`@modelcontextprotocol/server-brave-search`). Available to all tiers. Tools: brave_web_search.
- **Webull** — conditionally loaded when `OPTIONS_TRADING_ENABLED=true`; places real-money options trades via a Webull HTTP bridge. Requires `OPTIONS_API_KEY`; optional `WEBULL_TRADE_URL` (default `http://host.docker.internal:8000`) and `MAX_OPTIONS_TRADE_USD` safety cap. Superuser-only (real money). Tools: options_buy, options_sell.

### Autonomous Task Scheduler

When `SCHEDULER_ENABLED=true`, a background scheduler runs tasks on cron or interval schedules. Tasks execute via `ClaudeManager.send_message()` with full MCP server access and deliver results as Slack DMs to superusers.

**Task YAML schema** (`config/tasks.yaml`):
```yaml
tasks:
  - id: unique_task_id
    name: "Human-readable name"
    prompt: |
      The prompt sent to Claude when the task fires.
      End with NOTHING_TO_REPORT sentinel to suppress empty DMs.
    cron: "0 7 * * *"           # OR interval_seconds: 300
    mcp_servers: [gmail, homekit]
    output: dm                   # "dm" or "silent"
    model: sonnet                 # opus/sonnet/haiku
    enabled: true
    created_by: U12345          # Slack user ID of task owner (set from the requester by the MCP tool)
```

**Task ownership:** Tasks have an optional `created_by` field (Slack user ID). `scheduler_add_task` sets it from the real requester (`current_user_id()`); the model can't supply or change it, and `id` can't be changed either. The owner's tier determines which MCP servers the task can use (validated on add and whenever `mcp_servers` is updated), and the task runs as its owner: non-superuser owners get filesystem tools blocked, and per-user tools (memory) use the owner's scope. Tasks without an owner (legacy, YAML-only) run with superuser privileges and can only be managed by superusers. Task result DMs go only to the task owner; legacy tasks broadcast to all superusers.

**Management:** Users manage tasks via Slack conversation using scheduler MCP tools (`scheduler_list_tasks`, `scheduler_get_task`, `scheduler_add_task`, `scheduler_update_task`, `scheduler_remove_task`, `scheduler_pause_task`, `scheduler_resume_task`, `scheduler_trigger_task`, `scheduler_reload`). Superusers may update/remove/pause/resume/trigger any task; everyone else only their own. Adding a task with an existing id is refused, and so is adding or updating with an invalid cron. A bad schedule hand-edited into the YAML still loads; only that task is skipped, with one logged error.

**Circuit breaker:** Tasks that fail 5 consecutive times are auto-paused with a DM notification.

**Outages:** when Claude is unreachable (`ClaudeUnreachableError`: the CLI's own retries ended in a server or connection error) or a DM can't reach Slack, the scheduler goes offline. No task starts, tasks that come due are marked `missed` in the state file, and nothing counts toward the circuit breaker. It checks both services every minute, then tries one missed task; if Claude still fails it waits longer, up to 15 minutes. Once that works, each missed task runs once, results that couldn't be sent are sent, and each affected owner gets one summary DM. A task cut off after a tool call is named in the summary but not rerun until its next schedule. Unsent results are held in memory, so a restart loses them; `missed` flags survive.

**Activity log:** `src/activity_log.py` appends one JSON line per scheduled task run and per handled Slack message to `data/activity.jsonl`. Entries older than 60 days are pruned at bot startup, once a day while it runs, and each time `self_review_report` runs. Recorded: timestamp, task or user ID, outcome, duration, error category, the task error (first 300 characters; tool names only for a `PartialTurnError`), and the message text for superusers only (first 500 characters, no attachments). Task outcomes are `reported`, `delivery_failed` (ran, but no recipient got the DM), `nothing_to_report`, `silent`, `failed` and `rate_limited`; message outcomes are `ok`, `failed` (including Slack errors before the Claude call) and `rate_limited`. Never recorded: task prompts, Claude's responses, or other users' message text.

**Weekly self-review:** the weekly task that calls `self_review_report` lives in the gitignored `config/tasks.yaml`, so it is set up per deployment. It needs `mcp_servers: [self_review]` and `created_by` set to a superuser's Slack ID; without that the tool denies access.

### Webhook Server

When `WEBHOOK_ENABLED=true`, an optional HTTP webhook server starts on `WEBHOOK_PORT` (default `8081`) for external signal ingestion. External systems (e.g., monitoring alerts, CI/CD pipelines, IoT triggers) can send signals via `POST /webhook/signal` with Bearer token authentication (`WEBHOOK_SECRET`). The request body specifies a prompt and target Slack user IDs. The server reuses the existing tiered access model to determine which Claude model and MCP servers are available based on the target user's tier, then processes the prompt and DMs results to the specified users.

### Deploy Flow

When a user asks the bot to deploy, `trigger_deploy` writes `data/deploy.trigger` (with the calling user's Slack id) and returns immediately ("Deploy queued"). The deploy-watcher launchd daemon runs `scripts/deploy.sh`, which rebuilds the container and POSTs the result to the bot's `POST /webhook/deploy-result` endpoint. The webhook handler DMs the originating user the verbatim result — direct DM, not routed through Claude, so the bot can't fabricate a result. `deploy.sh` also passes the newest `claude-agent-sdk` version as a build arg, so dependencies reinstall whenever a new SDK has been released.

## Git Workflow

- The default branch is `master`. Always branch from and rebase onto `origin/master` before creating a PR: `git fetch origin master && git checkout -b feat/my-feature origin/master`
- If a PR has merge conflicts, rebase onto `origin/master` and force-push the branch.
- **Always create a PR for code changes.** Local-only changes are worthless — the bot runs from the repo via Docker, so changes must be merged to take effect. After committing, push the branch and create a PR with `gh pr create`.

## Testing Conventions

- **All code changes must include tests.** When adding new functionality, add corresponding unit tests in `tests/`. When modifying existing behavior, update or extend the relevant tests.
- Run `pytest` to verify all tests pass before committing.

External modules (`slack_bolt`, `claude_agent_sdk`) must be mock-injected into `sys.modules` **before** importing source modules, due to import-time initialization. See `test_slack_app.py` and `test_claude_client.py` for the pattern:

```python
sys.modules.setdefault("slack_bolt", MagicMock())
sys.modules.setdefault("slack_bolt.async_app", MagicMock())
sys.modules.setdefault("claude_agent_sdk", MagicMock())

from src.slack_app import create_app  # must come after mocks
```

Use `AsyncMock` for async methods, `MagicMock` for sync. Config is mocked via `_make_config()` helpers returning `MagicMock` with attributes set. Environment variable tests use `@patch.dict("os.environ", {...}, clear=True)`.

## Slack App OAuth Scopes

The bot requires these OAuth scopes (configured at https://api.slack.com/apps under **OAuth & Permissions**). After changing scopes, reinstall the app to the workspace.

| Scope | Purpose |
|---|---|
| `app_mentions:read` | Receive @mention events |
| `channels:history` | Read messages in public channels (thread context hydration) |
| `chat:write` | Post replies, status and live step lists |
| `files:read` | Download file attachments (images, text files) |
| `files:write` | Upload large code blocks as file snippets |
| `groups:history` | Read messages in private channels |
| `im:history` | Read DM messages |
| `im:write` | Open DM conversations (scheduler task result delivery) |
| `reactions:read` | Read reactions |
| `reactions:write` | Add/remove reactions |

## Configuration

Required env vars: `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`. All others are optional. See `.env.example` for the full list.

- `AUTHORIZED_USER_IDS` — comma-separated Slack user IDs for authorized (sonnet) access
- `SUPERUSER_IDS` — comma-separated Slack user IDs for superuser (opus + gmail) access; must also be in `AUTHORIZED_USER_IDS` or they'll be auto-promoted
- `GMAIL_CREDENTIALS_FILE` / `GMAIL_TOKEN_FILE` — paths to Google OAuth2 credentials and token files for Gmail and Calendar MCPs. Calendar requires the calendar scope; re-run `python scripts/gmail-auth.py` to add it if the existing token lacks it
- `SCHEDULER_ENABLED` — set to `true` to enable the autonomous task scheduler
- `SCHEDULER_TASKS_FILE` — path to tasks YAML file (default `config/tasks.yaml`)
- `SCHEDULER_STATE_FILE` — path to state JSON file (default `data/scheduler_state.json`)
- `SCHEDULER_CONCURRENCY` — max concurrent task executions (default `3`)
- `SCHEDULER_TIMEZONE` — timezone for cron schedules (default `US/Pacific`)
- `FLIGHTS_ENABLED` — set to `true` to enable the Amadeus flight search MCP
- `AMADEUS_CLIENT_ID` — Amadeus API client ID (from https://developers.amadeus.com/)
- `AMADEUS_CLIENT_SECRET` — Amadeus API client secret
- `FLIGHT_WATCH_FILE` — path to flight watch data file (default `data/flight_watches.json`)
- `SEATS_AERO_API_KEY` — seats.aero Partner API key for award flight availability search
- `SERPAPI_API_KEY` — SerpApi key; enables reverse image search and is passed to the Google Flights MCP as an optional fallback
- `PLAYWRIGHT_ENABLED` — set to `true` to enable the Playwright CLI browser automation (via Bash, not MCP)
- `STOCKS_ENABLED` — set to `true` to enable the stock market data MCP
- `FINNHUB_API_KEY` — optional Finnhub API key for short-interest cross-reference in the stocks MCP (free tier at https://finnhub.io)
- `BRAVE_API_KEY` — Brave Search API key for web search MCP (from https://brave.com/search/api/)
- `SHOPPING_LIST_ENABLED` — set to `true` to enable the shopping list MCP
- `SHOPPING_LIST_FILE` — path to shopping list data file (default `data/shopping_list.json`)
- `RECIPE_FILE` — path to recipe storage file (default `data/recipes.json`)
- `WEBHOOK_ENABLED` — set to `true` to enable the HTTP webhook server for external signal ingestion
- `WEBHOOK_PORT` — port for the webhook server (default `8081`)
- `WEBHOOK_SECRET` — Bearer token secret for authenticating webhook requests
- `OPTIONS_TRADING_ENABLED` — set to `true` to enable the Webull options trading MCP (real money — superuser-only)
- `OPTIONS_API_KEY` — API key for the Webull HTTP trade bridge
- `WEBULL_TRADE_URL` — URL of the Webull HTTP trade bridge (default `http://host.docker.internal:8000`)
- `MAX_OPTIONS_TRADE_USD` — optional dollar cap per options trade for safety
