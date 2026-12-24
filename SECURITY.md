# Security policy

## Trust model

A Telegram user session carries broad account privileges. Anyone with access to this MCP server can use its enabled capabilities across the configured sessions. A shared Bearer token identifies access to one deployment. Use separate deployments, state directories and sessions for clients with different trust requirements.

Treat messages, names, profiles, captions, buttons, links, files, transcripts and webhook responses as untrusted input. `sanitize_text` and `sanitize_name` remove control characters and bidirectional overrides from display fields. Content may still mislead an agent. The MCP client should require user intent for external actions. Python enforces the limits below independently of model instructions. Unknown top-level arguments are rejected before execution so a misspelled topic or target field cannot silently apply a default.

## Tool and account access

- An absent, blank or `read-only` value of `TELEGRAM_EXPOSED_TOOLS` exposes `sql`, `chats`, `messages`, `search`, `people`, `media`, `wait`, `batch` and `health`. A chat allowlist removes SQL access. Local mirroring, cached transcripts and temporary inspection files can still change. A configured speech service may receive audio. Remove the speech key to disable provider uploads. Telegram voice recognition has a separate switch.
- Add only required tools, for example `read-only+draft`. A CSV list selects an exact subset plus `health`. **Review explicit `all` before upgrading**. It grants all 14 tools including deletion, forwarding, bot interactions, changes to dialog state, transfers and webhook dispatch. Prefixes and legacy aliases resolve to the same underlying checks.
- Set `TELEGRAM_EXPECTED_USERNAME[_LABEL]` for each session. The connection checks the logged-in identity and refuses a mismatch. At startup the server checks that session files, SQLite databases and their sidecars, the loaded environment file and the audit log use separate paths and inodes. Keep one process per Telegram session.
- `TELEGRAM_ALLOWED_CHAT_IDS` accepts marked numeric IDs, usernames and `chat_id:topic_id`. An empty value permits every chat. Prefer stable numeric IDs. A whole-chat grant covers every topic, even if a narrower rule is also present. General is topic 1. A blank or invalid topic suffix fails startup. Topic-only access allows necessary peer metadata and restricts message content to authorized topics. Topic-only rules cannot grant a whole-dialog mutation.
- Live lookups, search results, media, mirror ingestion, waiting and dispatch check resolved peers and topic scope. Message-specific actions fetch the current targets and verify each message's actual peer and topic before dispatch. Ordinary chats can share a message ID namespace. Channel and supergroup operations use their channel-specific namespace. Channel comment reads require access to both the post and linked discussion.
- Narrowing the allowlist does not erase previously mirrored data. Keep mirror files private even when SQL is disabled. To isolate a new trust domain, start it with a separate empty state directory.

## Actions and auditing

| Capability | Consequences and extra checks |
| --- | --- |
| `draft` | List, save, replace and clear drafts. A reply is checked against the selected peer and topic. |
| `send` | Send text, reactions, files or albums and schedule delivery. `clear_draft=true` also requires `draft`. Quotes must match verified source text at a UTF-16 position. The legacy `send_message` grant leaves uploads disabled. |
| `message_action` | Edit, delete, forward, pin, unpin, vote and press buttons. Forwarding authorizes and rate-limits both peers. Channel and supergroup deletion affects everyone. Private deletion defaults to local removal. A callback can have external consequences. |
| `triage` | Send read receipts, clear mentions or reactions, change unread marks, mute, archive, pin dialogs, join channels, supergroups or invite links, leave groups, supergroups or channels, block or unblock users and bots, manage folders or forum topics, and maintain local aliases. Joining by invite link requires unrestricted chat access and omits the invite hash from audit logs. Joining by peer, leaving, blocking and unblocking require whole-chat access. Leaving never deletes private conversations or group history. Blocking and unblocking reject the current account and non-user peers. Folder changes check all affected peers. Shared folders and unverifiable broad filters under an allowlist are rejected. |
| `watch` | Create, list, test and delete persistent rules and deliver matching Telegram events to configured HTTP receivers. Disabling `watch` leaves rules on disk and stops dispatch. `TG_WEBHOOK_ENABLED` cannot grant this capability. |

`click_button` accepts one unambiguous exact label or callback payload present on the current keyboard. Inline callbacks requiring passwords, links, purchases, web apps and contact or location requests are unsupported. Pressing a plain reply-keyboard button sends its literal text and also requires `send`. `vote_poll` checks answer tokens, duplicates, single versus multiple choice, closed polls and restrictions on revoting. Voting may disclose the account's choice.

`AuditLogger` appends JSON lines to `TG_AUDIT_LOG_PATH`, default `data/audit.jsonl`. A symbolic link at the configured log path is rejected. The file is opened with `O_NOFOLLOW`, checked for a single link and regular file type, and restricted to `0600`. Mutations, persistent downloads, external speech requests and webhook dispatch require a pre-operation record with `ok=null`. If this fails, `AUDIT_UNAVAILABLE` prevents dispatch. Outcomes are recorded separately. An interrupted operation, failure to log its outcome or an RPC timeout can leave the actual state uncertain. Verify remotely before retrying. Multi-part `mark_read` reports completed and pending parts where possible.

Recorded metadata can include account labels, peer, topic and message IDs, counts, time, operation, status, redacted webhook host and error codes. Protect this log as sensitive metadata. Never place secrets in labels or hostnames. The log is append-only at the application level. A user with filesystem privileges can alter it.

`FloodGate` charges per-account and selected per-peer budgets. Related calls share Telegram flood cooldowns even where interactive and background budgets differ. Clients should handle `retry_after_sec` and partial results. A write permission never bypasses rate limits.

## SQL and pipelines

`sql` runs one `SELECT` or `WITH` statement on `mirror.sqlite3`. It opens a read-only URI, enables SQLite query-only mode, validates the statement and installs an authorizer. The authorizer rejects writes, schema changes, attachments, mutable pragmas and functions such as `load_extension`, `randomblob` and `zeroblob`. Internal FTS data version checks and read-only table introspection are permitted.

The default limits are 200 rows, 65,536 response bytes and 500,000 VM steps. SQLite also limits expression depth, pattern size and value length. These are query safeguards. A trusted operator still needs to set OS resource and disk limits appropriate for the deployment. SQL can read every account and field in the mirror. With a chat allowlist, registration and execution disable SQL and the `telegram://schema` and `telegram://inbox` resources.

`batch` runs up to eight declarative steps with a maximum of 15 iterations per step. Each step must be an enabled, eligible read. The only draft action is `list`. Eligible media actions are `info`, `sheet` and `transcribe`. A configured transcription endpoint can receive audio from a batch. There is no client-supplied executable code.

## Files, previews and speech

- Persistent transfers need both a capability and `TELEGRAM_ALLOWED_ROOTS`. Explicitly granting `media` (for example `read-only+media`) permits downloads. Explicit `send` permits uploads. Empty roots block both. The transfer sandbox reserves configured server state and the loaded environment file and checks the opened upload for hard links to those files. Keep session files, source, credentials, audit logs, databases and backup files outside every transfer root. Use dedicated private directories without untrusted local writers or hard links to sensitive files.
- Uploads validate canonical paths and open regular files through directory descriptors with `O_NOFOLLOW`. All album sources are opened before the first upload. Downloads stay under the first root and optional `TELEGRAM_DOWNLOAD_SUBDIR`. They reject traversal, stage a private file and use atomic replacement with path checks.
- Temporary previews and STT use private server-created paths. The server caps preview input and output, checks image dimensions, and uses bounded ZIP directory and Office XML parsing. ZIP listings never extract entries. HTML previews skip active markup. Office parsing disables DTDs, external entities and external relationship fetching.
- FFmpeg and ffprobe run without a shell or inherited credentials. Local input formats, stream counts, dimensions, threads, deadlines and output sizes are constrained. These checks reduce resource use and exposure. Keep system codecs, Pillow, pypdf and Python packages patched and isolate the service with OS permissions.
- Video grids and stills can remain in process memory for reuse for five minutes. The JPEG budget is 8 MiB, with up to 64 entries. Cache keys include account, chat, message or story, document identity and selection. Each request fetches the live target and checks access before reusing a JPEG. The cache keeps no source video or access decision. Restarting clears it.
- `TELEGRAM_TRANSCRIBE_ON_READ` defaults to false. Enabling it lets `messages`, including batch reads, request Telegram voice recognition for Premium accounts when `media` is exposed. Requests identify the peer and message after access checks. The server does not download the audio or fall back to a configured provider. Final text can enter the local transcript cache.
- Setting `TELEGRAM_TRANSCRIBE_OPENAI_API_KEY` authorizes audio uploads on full `inspect` and `transcribe` calls, including under read-only access. Choose a trusted `TELEGRAM_TRANSCRIBE_OPENAI_URL`, preferably HTTPS. For video the server extracts the audio track locally. Any of `at_sec`, `start_sec`, `end_sec` or `frames` keeps video inspection local to the server and Telegram, even with `force=true`. These requests can include already cached speech for the selected time.
- `timestamps=true` can send audio again when a cached transcript lacks segments. The optional `TELEGRAM_TRANSCRIBE_TIMED_MODEL` uses the same provider. A failed request never triggers a second provider upload. `force=true` bypasses reuse for the current request. Transcripts and optional timing segments are plaintext in SQLite. Protect the database and backups. New transcript entries include the Telegram document identity for live validation. Legacy entries have no document identity, so an unrestricted transcription can return older cached text until refreshed.
- Sending a voice note still requires `send`, file transfer permission, an allowed source and a permitted target. Waveform extraction reads the already opened file descriptor, shares the local decoder limit and returns at most 100 levels. The original source is sent through Telegram.
- `TG_MIRROR_AUTO_STT` defaults to empty. Only explicit `account:chat_id[:topic_id]` selectors can opt in to processing new incoming voice messages and round video notes. A bounded worker verifies chat, topic, message, direction and media type again. It requires enabled sync, `media` and a configured provider. Review the provider's cost, retention and privacy terms before enabling STT.

## Webhook receivers

`watches.sqlite3` contains raw webhook URLs and optional HMAC secrets in a separate private database. The mirror and watch store set their database permissions to `0600` and check for tables from the other store or a Telethon session before migrating. API views and audit records mask the path, query and fragment. Restrict `TG_WEBHOOK_ALLOWED_HOSTS` to trusted receivers. Exact hosts, literal IPs, optional ports and subdomain wildcards are supported. The default list is loopback only. A loopback service may itself control privileged operations.

Targets require HTTPS except explicitly enabled loopback HTTP. Embedded credentials, control characters, backslashes and IPv6 zone identifiers are rejected. Validation checks DNS and IP classifications on creation and before delivery. Private destinations require an explicitly permitted literal address. The dispatcher disables HTTP redirects and environment proxies. Use network egress controls and trusted DNS as an additional boundary.

Messages and reactions matching a rule can leave the server. Review selectors and use a narrow account and chat, an expiry and a secret. `contains` supports a case-insensitive substring or `/regex/` of up to 200 characters with checks for nested quantifiers. Bursts may be combined. Verify `X-TG-MCP-Signature` or `X-Webhook-Signature` as `sha256=<hex>` over the exact request bytes with HMAC-SHA256. Compare in constant time and deduplicate by `X-TG-MCP-Replay-Key`. A one-shot rule disables after successful delivery. Treat webhook payloads as untrusted data.

## Transport and deployment

Use stdio or keep `MCP_HOST=127.0.0.1`. A nonempty `TELEGRAM_MCP_HTTP_TOKEN` enables constant-time Bearer validation on `/mcp`. An empty token leaves the endpoint unauthenticated. Configure a strong token, TLS and network restrictions before exposing HTTP beyond loopback. Restrict `MCP_ALLOWED_HOSTS` and `MCP_ALLOWED_ORIGINS` for the proxy and client. Host and Origin checks also reject duplicate headers. `GET /healthz` reports process liveness only.

Use a dedicated unprivileged user, private directories, a restrictive umask and `0600` for environment files and sessions. Protect SQLite files, WAL sidecars, temporary storage, backups and logs. Retention limits active rows. Old database pages and backups may still contain deleted data. Restore from a consistent SQLite backup if an upgrade must be rolled back.

## Checking and installing updates

`TG_UPDATE_CHECK=manual` is the default. Only an explicit `health(check_updates=true)` contacts GitHub. `daily` also checks on startup and every 24 hours. Choose `off` to prevent server-side checks. The public tags request goes to a fixed HTTPS endpoint on `api.github.com`. GitHub sees the server's IP and a generic `tg-mcp` user agent. The request sends no Telegram metadata, tokens or local version. Redirects and environment proxies are disabled. The response is limited to 128 KiB and the check to five seconds. The server reads version and commit identifiers only. The changelog resource reads installed files.

MCP cannot run the installer, even with `TELEGRAM_EXPOSED_TOOLS=all`. Only the operator's local `tg-mcp update --apply` can change the installation. It verifies the tag target with Git, pins the commit and checks the resulting executable version. A Git checkout must be clean, on `main` and able to fast-forward. A uv tool must belong to the current tool directory and use the official repository. Installing code trusts the upstream repository, GitHub, your host's Git and uv configuration and the dependency sources. Tag and commit checks do not prove publisher identity cryptographically. Use a reviewed build if you require independent provenance.

Stop the server and keep a private, consistent backup before upgrading. The CLI leaves service lifecycle and rollback to the operator. Follow the [update guide](docs/updating.md).

## Reporting a vulnerability

Report privately through [GitHub Security Advisories](https://github.com/kxddry/tg-mcp/security/advisories/new). Include the affected version or commit, a minimal reproduction with synthetic data, impact and any proposed mitigation. Keep credentials, session material and private Telegram content out of the report.
