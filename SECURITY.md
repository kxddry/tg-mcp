# Security Policy

## Threat Model

`tg-mcp` connects an AI agent or MCP client to one or more live Telegram MTProto user sessions. Because a Telegram user session carries broad account privileges and ingests untrusted content from external senders (messages, captions, bios, filenames, channel posts), every security boundary in `tg-mcp` is enforced in server-side Python code rather than prompt instructions.

Primary risks addressed by the architecture:

1. **Prompt injection escalating to unintended writes or data exfiltration** (sending messages, registering webhooks to attacker hosts, reading local files).
2. **SQL injection or resource exhaustion** via the local SQLite mirror (`tg_sql`).
3. **SSRF, DNS rebinding, and secret leakage** via outgoing webhook watches (`tg_watch`).
4. **Directory traversal and symlink attacks** during media downloads or file uploads (`tg_media`, `tg_send`).
5. **Unauthorized local or network access** to the Streamable HTTP endpoint (`/mcp`).

## Enforced Security Boundaries

### 1. Tool Exposure, Session Binding, and Chat Allowlists

- **Opt-in write and push boundaries**: `TELEGRAM_EXPOSED_TOOLS` controls which tools are registered at startup. Recommended production defaults are `read-only` or `read-only+tg_draft`. Tools excluded by policy are omitted from `tools/list` and rejected in code if invoked directly.
- **Granular download and upload gates**: `tg_media(action="download")` and `tg_send(file_path=...)` remain disabled unless explicitly permitted by `TELEGRAM_EXPOSED_TOOLS` and backed by `TELEGRAM_ALLOWED_ROOTS`.
- **Chat and forum-topic allowlist**: `TELEGRAM_ALLOWED_CHAT_IDS` accepts numeric chat IDs, `@usernames`, and topic-scoped rules (`chat_id:topic_id`). Access is checked before live reads, writes, downloads, mirror sync, and webhook dispatch.
- **Session identity lock**: Setting `TELEGRAM_EXPECTED_USERNAME[_LABEL]` verifies the authorized Telegram username on connect and refuses to serve calls (`EXPECTED_USERNAME_MISMATCH`) if the session file belongs to a different account. Duplicate session files across account labels are rejected at startup.
- **Audit trail**: Write operations (`tg_draft`, `tg_send`), webhook lifecycle/delivery events (`tg_watch`), and media downloads are logged to append-only JSONL (`audit.jsonl`) with redacted webhook URLs.

### 2. SQLite Read-Only Sandbox (`tg_sql`)

`tg_sql` runs against `mirror.sqlite3` inside a multi-layer SQLite sandbox (`tg_mcp/sql_guard.py`):

- Opened strictly read-only via SQLite URI `file:<path>?mode=ro` plus `PRAGMA query_only = ON`.
- A SQL lexer rejects empty statements, multi-statement batches (`;`), unterminated comments/literals, and any top-level statement other than `SELECT` or `WITH`.
- A SQLite `set_authorizer` callback allows only `SQLITE_SELECT`, `SQLITE_READ`, `SQLITE_FUNCTION`, and `SQLITE_RECURSIVE` (plus `PRAGMA main.data_version` required internally by FTS5 and read-only `pragma_table_info` / `pragma_table_xinfo`), denying all DDL, DML, `ATTACH`, `DETACH`, and mutating `PRAGMA` operations.
- Dangerous built-in functions (`load_extension`, `zeroblob`, `randomblob`) are explicitly denied.
- Engine-level limits bound memory and CPU per query:
  - `SQLITE_LIMIT_LENGTH` (`max(max_bytes * 4, 262_144)`)
  - `SQLITE_LIMIT_LIKE_PATTERN_LENGTH` (`512`)
  - `SQLITE_LIMIT_EXPR_DEPTH` (`200`)
  - VM `set_progress_handler` aborting queries beyond `TG_SQL_STEP_LIMIT` (default `500,000` steps)
  - Hard row (`TG_SQL_MAX_ROWS`, default `200`) and serialized payload (`TG_SQL_MAX_BYTES`, default `65536`) caps.
- **Allowlist safety**: When `TELEGRAM_ALLOWED_CHAT_IDS` is active, `tg_sql` (along with the `telegram://schema` and `telegram://inbox` resources) is automatically disabled so arbitrary SQL queries cannot bypass chat or topic scoping.

### 3. Webhook SSRF Protection and Secret Isolation (`tg_watch`)

Persistent webhook watches (`tg_mcp/webhooks.py`) are hardened against SSRF, redirect pivots, and secret exfiltration:

- **Separate database**: Watch definitions, raw `webhook_url` values, and `hmac_secret` keys are stored in a dedicated `watches.sqlite3` file created with `0600` permissions, isolated from `mirror.sqlite3`. Even with `tg_sql` enabled, an agent cannot read stored webhook URLs or HMAC secrets.
- **Output redaction**: `tg_watch(action="list")` and `audit.jsonl` return only `webhook_url_redacted` (query strings and fragments stripped; inner path segments longer than 8 characters masked as `***`) and a boolean `has_secret`.
- **Host allowlist**: Outgoing deliveries must match `TG_WEBHOOK_ALLOWED_HOSTS` (default: `127.0.0.1,localhost,::1`). Supports exact hosts/IPs, `host:port`, and `*.domain.com`.
- **Scheme and URL validation**: Plain `http://` is permitted only for loopback hosts (`127.0.0.1`, `localhost`, `::1`) when `TG_WEBHOOK_ALLOW_HTTP_LOOPBACK=true`. Non-loopback targets require `https://`. Embedded credentials (`user:pass@host`), control characters, backslashes, and IPv6 zone identifiers (`%`) are rejected.
- **DNS and IP SSRF checks**: Hostnames are resolved both when creating a watch and immediately before every HTTP delivery. Every resolved IP (with IPv4-mapped IPv6 addresses unwrapped) is verified to reject loopback rebinding, link-local (`169.254.0.0/16`, `fe80::/10`), multicast, unspecified, private (`RFC 1918` / `fc00::/7`), and non-global addresses unless explicitly allowlisted as literal IPs.
- **No redirects**: Outgoing webhook requests use `httpx.AsyncClient(follow_redirects=False)` so 3xx responses cannot pivot to disallowed hosts.
- **Payload signing and ReDoS guard**: Optional HMAC-SHA256 signatures are sent in `X-TG-MCP-Signature` and `X-Webhook-Signature` (`sha256=<hex>`). Regex `contains` filters (`/pattern/`) are capped at 200 characters and rejected if nested catastrophic quantifiers are detected.

### 4. Filesystem Sandbox and `O_NOFOLLOW` Downloads

File reads (`tg_send(file_path=...)`) and media downloads (`tg_media(action="download")`) enforce strict path isolation (`tg_mcp/security.py`, `tg_mcp/tools/media_tools.py`):

- Fail-closed when `TELEGRAM_ALLOWED_ROOTS` is unset.
- Paths are canonicalized with `Path.resolve(strict=True)` and verified against `TELEGRAM_ALLOWED_ROOTS`; `..` segments in `subdir` are rejected.
- Downloads are staged inside the resolved destination directory using `os.open(..., os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)`, stream-copied in chunks, checked to confirm the destination is not a symlink both before and after atomic `os.replace`, and re-verified to stay inside `TELEGRAM_ALLOWED_ROOTS`.

### 5. Streamable HTTP Transport Hardening

- **Bearer authentication**: When `TELEGRAM_MCP_HTTP_TOKEN` is set, `/mcp` enforces constant-time token comparison (`hmac.compare_digest`) and returns HTTP `401` JSON-RPC errors on missing or invalid credentials. Always set a high-entropy token before binding any non-loopback interface.
- **DNS-rebinding and CORS guards**: Enabled via MCP SDK `TransportSecuritySettings(enable_dns_rebinding_protection=True)` and ASGI middleware validating `Host` (HTTP `421` on mismatch or duplicate headers) and `Origin` (HTTP `403` on disallowed or duplicate headers) against `MCP_ALLOWED_HOSTS` and `MCP_ALLOWED_ORIGINS`.
- **Minimal health probe**: `GET /healthz` returns only `{"ok": true}` without exposing account names, tools, or runtime metadata.

### 6. Prompt-Injection Posture and Declarative Pipelines

- External strings from Telegram are cleaned via `sanitize_text` / `sanitize_name`, stripping ASCII control characters and Unicode bidirectional override/isolate characters (`U+202A` to `U+202E`, `U+2066` to `U+2069`).
- Server instructions explicitly classify message text, captions, bios, usernames, and filenames as untrusted data.
- `tg_batch` executes strictly declarative JSON pipelines (up to 8 steps, max 15 `for_each` items, capped `max_bytes`) with zero `eval` or `exec`, restricted to read-only tools and read-only sub-actions (`tg_send`, `tg_watch`, `tg_draft(save/clear)`, and `tg_media(download)` are forbidden inside `tg_batch`).
- `FloodGate` enforces per-category sliding-window budgets and fail-fast `FloodWait` circuit breakers so loops cannot hammer MTProto endpoints.

## Deployment Checklist

- Store `.env` and `*.session` files with `0600` permissions outside any web root or repository.
- Run with `TELEGRAM_EXPOSED_TOOLS=read-only` or `read-only+tg_draft` unless autonomous sending is explicitly required.
- Set `TELEGRAM_EXPECTED_USERNAME[_LABEL]` for every account.
- Keep `MCP_HOST=127.0.0.1` unless fronting with TLS and a strong `TELEGRAM_MCP_HTTP_TOKEN`.
- Keep `TG_WEBHOOK_ALLOWED_HOSTS` scoped to the exact receiver hostnames you control.

## Reporting a Vulnerability

Please do not open a public GitHub issue for security vulnerabilities.

Instead, report vulnerabilities privately through **GitHub Security Advisories** ("Security" tab -> "Report a vulnerability" in the repository). Include:

- Affected version or commit SHA
- Reproduction steps or proof of concept
- Impact assessment and any suggested mitigation

Reports are acknowledged as quickly as possible, and coordinated disclosure is preferred so users can upgrade before details are published.
