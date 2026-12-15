# tg-mcp Architecture Specification (v1.2)

Design principles (from Anthropic *Unhobbling Agent Harnesses*):

1. **12 orthogonal wide tools** (9 read + 3 opt-in write/push boundaries) instead of 100+ overlapping narrow endpoints.
2. **One concise MCP server `instructions` block** generated dynamically from configured accounts (no boilerplate boosters inside every tool description).
3. **Hard security boundaries enforced in Python code**: `TELEGRAM_EXPOSED_TOOLS`, `TELEGRAM_ALLOWED_CHAT_IDS` (including `chat_id:topic_id`), `TELEGRAM_ALLOWED_ROOTS`, `TELEGRAM_EXPECTED_USERNAME_*`, `AuditLogger`, `FloodGate`, SQLite read-only authorizer, and webhook SSRF validation.
4. **Honest resource signals** in every tool response (`meta`: `account`, `elapsed_ms`, `timeout_ms`, `returned`, `scanned`, `truncated`, `next_cursor`, `rate_limit`).
5. **Hybrid read path**: local SQLite WAL + FTS5 mirror (`sql`) continuously updated by live Telethon handlers + live MTProto tools (`chats`, `messages`, `search`, `people`, `media`, `wait`, `batch`).
6. **Modern stack**: Python 3.13+, `uv_build`, `mcp >= 2.3.0` (`MCPServer`, protocol `2026-07-28`, SEP-2549 `cache_hints`, `InMemorySubscriptionBus`, Streamable HTTP + stateless JSON-RPC + `stdio`), `telethon >= 1.46.0`.

## Package Layout and Module Contracts

### Core Configuration, Models, Security, and Audit

- `tg_mcp/models.py`: `RateLimitSnapshot`, `EventRecord`, `TgMcpError`, `CallTimer`, `ok_response`, `err_response`.
- `tg_mcp/config.py`: `AppConfig` (with optional `TG_TOOL_PREFIX`, default `""`), `AccountConfig`, `TranscribeConfig`, `MirrorConfig`, `SecurityConfig`, `HttpConfig`, `WebhookSettings`, `load_config`, `parse_exposed_tools` (accepts canonical unprefixed names, legacy `tg_*` names, and old chigwell names), `parse_tool_prefix`, `READ_TOOLS` (9), `WRITE_TOOLS` (3: `draft`, `send`, `watch`), `ALL_TOOLS` (12).
- `tg_mcp/security.py`: `sanitize_text`, `sanitize_name`, `ChatAccessPolicy` (numeric IDs, `@usernames`, `chat_id:topic_id`), `PathSandbox`, `verify_bearer_token`, `require_tool_enabled`.
- `tg_mcp/audit.py`: `AuditLogger` (append-only JSONL audit log for writes, downloads, and webhook lifecycle/deliveries).

### MTProto Pool, FloodGate, and EventBus

- `tg_mcp/floodgate.py`:
  - `RateLimitSpec(max_calls, window_sec, peer_max_calls=None, peer_window_sec=None)`.
  - `FloodGate`: per-`(account, category)` and optional per-`(account, category, peer)` sliding-window rate limiter + per-account `FloodWait` circuit breaker.
  - Categories: `dialogs`, `history`, `search`, `public_search`, `resolve`, `media`, `write`, `draft`, `default`.
  - Fails fast with `TgMcpError("RATE_LIMITED", ..., retry_after_sec=...)` instead of sleeping silently across long waits.
- `tg_mcp/event_bus.py`:
  - `EventBus(max_events=2000)`: bounded ring buffer of `EventRecord` with monotonic `seq`, random `boot_id`, and `asyncio.Condition` waiters.
  - Supports `after_seq=-1` (future events only), `boot_id` restart detection, gap reporting, and `settle_sec` burst batching.
- `tg_mcp/clients.py`:
  - `AccountRuntime` and `ClientPool`: manages multi-account Telethon sessions, enforces `expected_username` on connect (`EXPECTED_USERNAME_MISMATCH`), rejects duplicate session files, resolves `t.me/` links and aliases, caches per-category global notify defaults (`GetNotifySettingsRequest`), and runs background health/reconnect checks.
  - Supports dependency-injected `client_factory` for offline unit and integration tests.

### SQLite Mirror, Syncer, and Read-Only SQL Sandbox

- `tg_mcp/mirror.py`:
  - `MirrorStore(db_path, retention_days=90)`: WAL-mode SQLite (`synchronous=NORMAL`, `busy_timeout=5000`).
  - Tables: `accounts`, `chats` (including global mute state, `unread_mark`, `raw_dialog_unread_count`, `synced_messages_count`, `oldest_synced_msg_id`, `history_complete`), `topics`, `messages`, `messages_fts` (FTS5 `unicode61`), `contacts`, `drafts` (`topic_id=0` means no topic), `folders`, `transcripts`, `transcripts_fts` (FTS5 `unicode61`), `sync_state`.
  - Thread-safe upserts, forum unread reconciliation (`reconcile_forum_unread`), alias management, transcript caching, retention pruning, and coverage stats.
- `tg_mcp/sql_guard.py`:
  - `execute_readonly_sql(...)`: opens `file:<path>?mode=ro`, sets `PRAGMA query_only = ON`, validates single `SELECT`/`WITH` statements, installs `set_authorizer` (allowing only `SQLITE_SELECT`, `SQLITE_READ`, `SQLITE_FUNCTION`, `SQLITE_RECURSIVE`, internal FTS5 `PRAGMA main.data_version`, and `pragma_table_info`/`pragma_table_xinfo`; denying `load_extension`, `zeroblob`, `randomblob`), enforces `SQLITE_LIMIT_LENGTH`, `SQLITE_LIMIT_LIKE_PATTERN_LENGTH`, `SQLITE_LIMIT_EXPR_DEPTH`, VM `set_progress_handler` step limits, and row/byte caps.
  - Automatically refuses execution (`SQL_DISABLED_WITH_CHAT_ALLOWLIST`) when `ChatAccessPolicy.enabled` is `True`.
- `tg_mcp/syncer.py`:
  - `MirrorSyncer`: initial bounded bootstrap sync, periodic refresh, forum topic reconciliation, live Telethon `NewMessage` / `MessageEdited` / `MessageDeleted` / `UpdateMessageReactions` handlers forwarding into `MirrorStore`, `EventBus`, `InMemorySubscriptionBus`, and `WebhookDispatcher`.
  - Strictly respects `FloodGate` and `ChatAccessPolicy`.

### Persistent Webhook Watches

- `tg_mcp/webhooks.py`:
  - `WatchStore`: isolated SQLite database (`watches.sqlite3`, mode `0600`) separate from `mirror.sqlite3` so `sql` cannot access raw `webhook_url` or `hmac_secret` values.
  - `validate_webhook_url`: enforces `TG_WEBHOOK_ALLOWED_HOSTS`, `https://` for non-loopback targets, optional `http://` loopback, and pre-request DNS/IP SSRF blocking (loopback rebinding, private, reserved, link-local, multicast, unspecified, IPv4-mapped IPv6).
  - `WebhookDispatcher`: matches incoming `EventRecord`s by account/chat/topic/sender/direction/`contains` (substring or ReDoS-screened `/regex/`), debounces bursts via `settle_sec` per `(watch_id, account, chat_id)`, handles `one_shot` and `ttl_sec`, signs bodies with HMAC-SHA256 (`X-TG-MCP-Signature`, `X-Webhook-Signature`), posts with `follow_redirects=False` and bounded retries, redacts URLs in API responses and `audit.jsonl`, and supports `send_test`.

### Modular Tool Suite (`tg_mcp/tools/`) and MCP Resources

- `tg_mcp/tools/context.py`: `AppContext` runtime container.
- `tg_mcp/tools/serializers.py`: Telethon-to-dict serializers, link/custom-emoji/topic extractors, folder matching, error unwrapping.
- `tg_mcp/tools/sql_tools.py`: `sql`.
- `tg_mcp/tools/chat_tools.py`: `chats` (multi-account fan-out, folder filters, global mute inheritance, forum topic unread reconciliation, `include` sections).
- `tg_mcp/tools/message_tools.py`: `messages` (single chat/topic including General `topic_id=1`, `unread_only`, `around_id`, multi-chat `chats`/`after_map` batch up to 20 chats).
- `tg_mcp/tools/search_tools.py`: `search` (`my_chats`, `public_chats`, quota-checked `public_posts`) and `people` (`resolve`, `profile`, `contacts`, `aliases`, `common_chats`, `photos`, `stories`).
- `tg_mcp/tools/media_tools.py`: `media` (`info`, inline JPEG `view`, contact-sheet `sheet` including `chat="feed"` stories feed and date-range chat photo grids, multi-peer `targets=[...]`, `inspect`, SQLite-cached STT `transcribe`, `O_NOFOLLOW` atomic `download`).
- `tg_mcp/tools/wait_tools.py`: `wait` (in-memory event bus long-poll with `settle_sec`).
- `tg_mcp/tools/batch_tools.py`: `batch` (declarative read-only pipeline up to 8 steps, `$step.path` / `$item.field`, `for_each`, `where`, `select`, hard `max_bytes` trimming, FloodGate partial stops, zero `eval`/`exec`).
- `tg_mcp/tools/health_tools.py`: `health`.
- `tg_mcp/tools/write_tools.py`: `draft` (`list`, `save`, `clear`) and `send` (text/file/reply/topic/silent/schedule/clear_draft, plus message reactions via `SendReactionRequest` with `msg_id`, `reaction`, `big`, and `remove_reaction`).
- `tg_mcp/tools/watch_tools.py`: `watch` (`list`, `create`, `delete`, `test`).
- `tg_mcp/tools/registry.py`: `build_server_instructions`, `register_tools` (policy-filtered registration honoring `TG_TOOL_PREFIX` and `ToolAnnotations`), and `register_resources` (`telegram://health`, `telegram://schema`, `telegram://inbox`).

### Server, Transport, and CLI

- `tg_mcp/server.py`: builds `AppContext` + `MCPServer` with lifespan hooks, SEP-2549 `cache_hints`, and `InMemorySubscriptionBus`.
- `tg_mcp/transport.py`: builds the hardened Starlette Streamable HTTP ASGI app (`/mcp` with `stateless_http=True`, `json_response=True`, `TransportSecuritySettings`, `HttpGuardMiddleware` for constant-time Bearer auth + Host/Origin validation + CORS preflight, and minimal `/healthz`). Supports both standard MCP clients and stateless JSON-RPC callers.
- `tg_mcp/cli.py` and `tg_mcp/cli_wizard.py`: `tg-mcp` entrypoint supporting interactive setup (`init`), health diagnostics (`doctor`), client snippet generation (`config`), and server execution (`--transport http|stdio`, `--host`, `--port`, `--env-file`, `--log-level`).
