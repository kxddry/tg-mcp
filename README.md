# tg-mcp

[![CI](https://github.com/kxddry/tg-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/kxddry/tg-mcp/actions/workflows/ci.yml)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)](https://www.python.org/downloads/)
[![MCP 2026-07-28](https://img.shields.io/badge/MCP-2026--07--28-brightgreen.svg)](https://modelcontextprotocol.io/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Clean-slate, agent-first Telegram MCP server built on Anthropic's *Unhobbling Agent Harnesses* principles and **MCP Python SDK v2** (`mcp>=2.3.0`, protocol `2026-07-28`, SEP-2549 `cache_hints`, `InMemorySubscriptionBus`, and MCP Resources).

Instead of exposing 100+ overlapping narrow endpoints, `tg-mcp` gives agents **12 orthogonal wide tools**, a continuously synced **SQLite WAL + FTS5 local mirror**, declarative read-only pipelines without `eval`/`exec`, contact-sheet media batching, and debounced webhook watches for waking sleeping agents.

## Why tg-mcp

- **Compact tool surface**: 12 wide tools (9 read + 3 opt-in write/push boundaries) keep tool schemas compact while covering multi-account dialogs, forum topics, stories, media, FTS5 search, batching, drafts, sending, and webhooks.
- **MCP SDK v2 native**: Streamable HTTP (`/mcp`) and `stdio` transports, stateless JSON-RPC compatibility, SEP-2549 `cache_hints` on `tools/list`, `resources/list`, and `server/discover`, plus `InMemorySubscriptionBus` backing live MCP Resources.
- **Honest runtime signals**: Every tool response returns `{ok, data|error, meta}` with `account`, `elapsed_ms`, `timeout_ms`, `returned`, `scanned`, `truncated`, `next_cursor`, and live `FloodGate` rate-limit budgets.
- **Hybrid read path**: Sub-millisecond local SQL/FTS5 queries via `sql` paired with live MTProto tools for fresh state, media, stories, profiles, and realtime events.
- **Security enforced in code**: Tool allowlists, chat/topic allowlists, `O_NOFOLLOW` path sandboxing, read-only SQLite authorizer + VM limits, SSRF-hardened webhooks in an isolated database, Bearer auth, DNS-rebinding guards, and JSONL audit logs.

## Quick Start (2 Minutes)

Requires Python 3.13+ (`uv` manages Python and dependencies automatically) and Telegram API credentials from [my.telegram.org/apps](https://my.telegram.org/apps).

### 1. Install

```bash
# Run directly from GitHub without installing
uvx --from git+https://github.com/kxddry/tg-mcp tg-mcp --help

# Or install globally as a uv tool
uv tool install git+https://github.com/kxddry/tg-mcp

# Or run from a local checkout
git clone https://github.com/kxddry/tg-mcp.git
cd tg-mcp
uv sync
```

### 2. Initialize, Verify, and Generate Client Config

```bash
# Interactive setup: writes .env and authorizes your Telegram session(s)
tg-mcp init

# Validate config, session files, permissions, and account connectivity
tg-mcp doctor

# Print ready-to-paste MCP client snippets (Streamable HTTP and stdio)
tg-mcp config
```

Or configure manually from [.env.example](.env.example):

```bash
cp .env.example .env
# Fill in TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_SESSION_NAME (or TELEGRAM_SESSION_STRING),
# TELEGRAM_EXPOSED_TOOLS, and TELEGRAM_MCP_HTTP_TOKEN.
```

### 3. Run the Server

```bash
# Streamable HTTP (default: http://127.0.0.1:8765/mcp + /healthz)
tg-mcp --transport http --host 127.0.0.1 --port 8765 --env-file .env

# Or stdio for local MCP clients
tg-mcp --transport stdio --env-file .env
```

## Tools and Resources

### 12 Tools (9 Read + 3 Opt-In Write/Push Boundaries)

| Tool | Boundary | Purpose |
| --- | --- | --- |
| `sql` | Read | Read-only SQL/FTS5 against the local SQLite mirror (`accounts`, `chats`, `topics`, `messages`, `messages_fts`, `contacts`, `drafts`, `folders`, `transcripts`, `transcripts_fts`). Auto-disabled when `TELEGRAM_ALLOWED_CHAT_IDS` is active. |
| `chats` | Read | List dialogs (`chat_type`, `unread_only`, `unmuted_only`, `archived`, `folder`, `account="all"`) or inspect a chat with `include` (`full`, `topics`, `participants`, `admins`, `banned`, `drafts`, `stats`, `folders`). |
| `messages` | Read | Live messages from one chat/topic (including General `topic_id=1`) or up to 20 chats in one call via `chats`/`after_map`. Supports `ids`, `around_id`, `after_id`, `before_id`, `unread_only`, `query`, `from_user`, dates, `kind`, and `include` (`reactions`, `buttons`, `read_by`, `stats`). |
| `search` | Read | Search across `my_chats`, `public_chats`, or global `public_posts` (Premium quota-checked with `check_only=true`; paid Stars are never spent). |
| `people` | Read | `resolve`, `profile`, `contacts`, `aliases` (supports `account="all"`), `common_chats`, `photos`, and `stories` (`active`, `pinned`, `archive`, `feed`). |
| `media` | Read / Download* | `info`, inline JPEG `view`, labeled JPEG contact `sheet`, PDF/text/video `inspect`, SQLite-cached STT `transcribe`, and sandboxed `download` (*requires download permission + `TELEGRAM_ALLOWED_ROOTS`). |
| `wait` | Read | Long-poll live `new`, `edit`, `delete`, and `reaction` events from the 2,000-event ring buffer with `after_seq`/`boot_id` resumption and `settle_sec` burst batching. |
| `batch` | Read | Declarative multi-step read-only pipeline (up to 8 steps) with `$step.path` / `$item.field` references, `for_each`, `where`, and `select`. Zero `eval`/`exec`. |
| `health` | Read | Diagnostics: account status, mirror coverage, syncer state, `FloodGate` budgets, STT config, webhook stats, security policy, uptime, and RSS memory. |
| `draft` | Opt-in Write | `list` (`account="all"` supported), `save`, and `clear` message drafts with optional `parse_mode`, `reply_to`, and `topic_id`. |
| `send` | Opt-in Write | Send text, sandboxed local files (`file_path`) with `parse_mode`, `reply_to`, `topic_id`, `silent`, ISO-8601 `schedule_at`, `clear_draft`, or message reactions (`msg_id`, `reaction`, `big`, `remove_reaction`). |
| `watch` | Opt-in Push | `list`, `create`, `delete`, and `test` persistent SSRF-hardened webhook watches (`TG_WEBHOOK_ENABLED=true` or explicit exposure in `TELEGRAM_EXPOSED_TOOLS`). |

> Tool names omit redundant prefixes because modern MCP clients already namespace tools by server name (for example `telegram -> chats`). For legacy flat-namespace clients, set `TG_TOOL_PREFIX=tg_` to expose `tg_chats`, `tg_messages`, etc.

### 3 MCP Resources

| Resource URI | Availability | Contents |
| --- | --- | --- |
| `telegram://health` | Always | Live JSON snapshot matching `health` (accounts, mirror stats, syncer, FloodGate budgets, policy). |
| `telegram://schema` | When no chat allowlist | SQLite mirror DDL (`sqlite_master`) and FTS5 `MATCH` quoting guidance. |
| `telegram://inbox` | When no chat allowlist | Compact snapshot of unread or unread-marked non-archived chats across all mirrored accounts. |

## Scale, Batching, and Declarative Code Mode

Agents waste turns and tokens when reading Telegram one chat or one image at a time. `tg-mcp` collapses common multi-step workflows into 1-2 tool calls:

- **Stories feed in 1 call**: `media(action="sheet", chat="feed")` renders active stories across your contacts into a single labeled JPEG contact sheet with cursor pagination and metadata.
- **Chat photo grids**: `media(action="sheet", chat=-1001234567890, from_date="2026-12-01", limit=16)` tiles recent photos from a chat or forum topic into one inline JPEG grid.
- **Multi-peer media batching**: `media(action="sheet"|"transcribe"|"info", targets=[{"chat": ..., "msg_id": ...}, ...])` processes heterogeneous messages, stories, and profile photos in one request.
- **Multi-chat message reads**: `messages(chats=[chat_a, chat_b, ...], after_map={"-100111": 450}, limit=20)` fetches incremental updates across up to 20 chats in a single call.
- **Declarative read-only pipelines (`batch`)**: Chain up to 8 read-only steps without `eval`/`exec` or shell access. Supports `$step.path` and `$item.field` references, `for_each` fan-out (capped at 15 items), `where` filtering (`gt`, `gte`, `lt`, `lte`, `ne`, `in`, `contains`, `exists`), `select` field projection, hard `max_bytes` trimming, and graceful partial results if `FloodGate` triggers mid-pipeline:

```json
{
  "steps": [
    {
      "id": "unread",
      "tool": "chats",
      "args": { "unread_only": true, "unmuted_only": true, "limit": 10 },
      "select": ["id", "title", "unread_count"]
    },
    {
      "id": "recent",
      "tool": "messages",
      "for_each": "$unread.chats",
      "limit": 5,
      "args": { "chat": "$item.id", "unread_only": true, "limit": 10 },
      "select": ["id", "date", "sender_name", "text"]
    }
  ]
}
```

- **~1 ms local SQL + FTS5 (`sql`)**: Query `messages_fts` and `transcripts_fts` (voice-note transcripts cached automatically by `media(action="transcribe")`) without touching Telegram's API:

```sql
SELECT m.account, c.title, m.msg_id, m.date_utc, m.sender_name,
       snippet(messages_fts, 0, '[', ']', '...', 12) AS hit
FROM messages_fts
JOIN messages m ON m.rowid = messages_fts.rowid
JOIN chats c ON c.account = m.account AND c.chat_id = m.chat_id
WHERE messages_fts MATCH '"tg-mcp" OR webhook*'
ORDER BY m.date_utc DESC
LIMIT 20
```

## Event-Driven Agent Activation (`watch`)

Instead of polling in a background loop, `watch` turns incoming Telegram messages into debounced, HMAC-signed HTTP webhooks that wake a sleeping agent session (for example, hosts supporting webhook-triggered tasks like T3 Code's `schedule_task(type="webhook")`):

```json
{
  "action": "create",
  "name": "client-reply",
  "chat": -1001234567890,
  "direction": "incoming",
  "contains": "/urgent|invoice/i",
  "settle_sec": 10,
  "one_shot": true,
  "ttl_sec": 86400,
  "webhook_url": "http://127.0.0.1:4123/webhooks/task-abc",
  "secret": "whsec_replace_with_shared_secret"
}
```

Key mechanics:

- **Burst debounce (`settle_sec`)**: People send messages in bursts. `watch` coalesces consecutive messages per `(watch_id, account, chat_id)` until `settle_sec` elapses quietly (bounded by a max-wait ceiling and 200-event batch cap), delivering the entire burst in one JSON payload (`event: "telegram.messages"`, `message_count`, `messages`).
- **One-shot or recurring**: `one_shot=true` disables the watch automatically after successful delivery; `ttl_sec` auto-expires watches on schedule.
- **Deduplication and verification**: Every POST includes `coalesce_key` and `replay_key` in the JSON body plus `X-TG-MCP-Event`, `X-TG-MCP-Watch-Id`, `X-TG-MCP-Replay-Key`, and optional HMAC-SHA256 `X-TG-MCP-Signature` / `X-Webhook-Signature` (`sha256=<hex>`).
- **Safe by default**: Disabled unless `TG_WEBHOOK_ENABLED=true` (or `watch` is added to `TELEGRAM_EXPOSED_TOOLS`), restricted to `TG_WEBHOOK_ALLOWED_HOSTS` (default: loopback only), and stored in a separate `0600` `watches.sqlite3` database inaccessible to `sql`.

## Accurate MTProto Semantics

Naive Telethon wrappers misreport mute state, forum unreads, and topic routing. `tg-mcp` handles these MTProto edge cases directly:

- **Global per-category mute inheritance**: Fetches Telegram account notification defaults (`GetNotifySettingsRequest` for users, groups, and channels) so `is_muted` and `unmuted_only=true` accurately reflect inherited mute settings, not only per-chat overrides.
- **Forum topic unread reconciliation**: Telegram's dialog-level `unread_count` on forum supergroups often remains stale after topics are read. `tg-mcp` reconciles forum unreads against per-topic unread sums (persisting `raw_dialog_unread_count` alongside reconciled `unread_count`) while still surfacing dialogs with an explicit manual `unread_mark=true`.
- **General topic (`topic_id=1`)**: Properly routes reads, mirror indexing, drafts, and sends targeting a forum's General topic (`id=1`), where Telegram omits `reply_to_top_id` on standard messages.
- **Honest mirror coverage**: `chats` records `history_complete`, `synced_messages_count`, `oldest_synced_msg_id`, and `oldest_synced_date_utc` so agents know whether a local `sql` aggregation covers full chat history or only the synced window.

## Security and Privacy Guardrails

All guardrails live in server-side code (see [SECURITY.md](SECURITY.md) for the full threat model and implementation details):

- **Least-privilege exposure**: Start with `TELEGRAM_EXPOSED_TOOLS=read-only` or `read-only+draft`.
- **Chat and topic scoping**: `TELEGRAM_ALLOWED_CHAT_IDS=-1001234567890:42,@team_chat` restricts reads, writes, sync, and webhooks; automatically disables `sql` and mirror resources when active.
- **Session username pinning**: `TELEGRAM_EXPECTED_USERNAME[_LABEL]` blocks calls if a session file resolves to an unexpected account.
- **SQLite sandbox**: `?mode=ro`, `PRAGMA query_only = ON`, authorizer allowlist, `SQLITE_LIMIT_LENGTH`, VM step cap, and byte/row limits.
- **Path sandbox**: `TELEGRAM_ALLOWED_ROOTS` with canonical path validation and `O_EXCL | O_NOFOLLOW` atomic staging for downloads.
- **HTTP transport hardening**: Constant-time Bearer auth (`TELEGRAM_MCP_HTTP_TOKEN`), DNS-rebinding `Host` guard, strict `Origin` + CORS allowlists, and minimal `/healthz`.

## Running as a Daemon

### systemd

Create `/etc/systemd/system/tg-mcp.service` (or `~/.config/systemd/user/tg-mcp.service`):

```ini
[Unit]
Description=tg-mcp Telegram MCP Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/srv/tg-mcp
ExecStart=/srv/tg-mcp/.venv/bin/tg-mcp --transport http --host 127.0.0.1 --port 8765 --env-file /srv/tg-mcp/.env
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/srv/tg-mcp/data /srv/tg-mcp/sessions

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now tg-mcp
curl -s http://127.0.0.1:8765/healthz
```

### Docker

```bash
docker build -t tg-mcp:latest .

docker run -d \
  --name tg-mcp \
  --restart unless-stopped \
  -p 127.0.0.1:8765:8765 \
  --env-file .env \
  -e MCP_HOST=0.0.0.0 \
  -e TG_DATA_DIR=/data \
  -e TELEGRAM_SESSION_DIR=/sessions \
  -v "$(pwd)/data:/data" \
  -v "$(pwd)/sessions:/sessions" \
  tg-mcp:latest
```

When binding `MCP_HOST=0.0.0.0` inside Docker, set `TELEGRAM_MCP_HTTP_TOKEN` and configure `MCP_ALLOWED_HOSTS` if accessing the container via a custom hostname or reverse proxy.

## Development

```bash
uv sync
uv run ruff check tg_mcp tests
uv run ruff format --check tg_mcp tests
uv run ty check tg_mcp
uv run pytest
```

## License

MIT. See [LICENSE](LICENSE).
