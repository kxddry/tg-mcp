# tg-mcp architecture and contracts (1.3)

The server connects one MCP client environment to one or more Telegram user sessions. Live reads answer questions about current state. SQLite + FTS5 supports local joins and repeated searches. A small declarative batch language moves filtering and projection to the server. Python checks permissions at registration and again during execution.

The design draws on [Unhobbling agent harnesses](https://claude.dev/blog/unhobbling-agent-harnesses/), [Code execution with MCP](https://www.anthropic.com/research/code-execution-with-mcp) and [Code Mode](https://blog.cloudflare.com/code-mode/). Here clients express data operations as JSON steps or a single read-only SQL statement. The server never executes client-supplied Python or JavaScript.

## Runtime and discovery

- Python 3.13+, Telethon 1.46+, MCP Python SDK v2, protocol `2026-07-28`. Use `uv sync --locked`. The entry point in `cli.py` supports `init`, `auth`, `config`, `doctor`, `update` and `serve`. The server accepts `--transport http|stdio`, host, port, log level and an environment file. A new wizard configuration defaults to an absolute data path beside the environment file. Stdio snippets use the installed launcher.
- `config.py` discovers account labels, session paths, expected usernames, allowed peers, paths, transport and service settings. See [.env.example](.env.example). `server.build_server` constructs `AppContext`, the client pool, mirror, rate limiter, event and resource subscription buses, optional watch dispatcher and optional speech worker. Lifespan starts the pool and syncer and drains or cancels background tasks before closing stores.
- `transport.py` serves stateless Streamable HTTP with JSON responses on `/mcp` and a process check on `/healthz`. `stdio` uses the same server and policy. Discovery has private five-minute cache hints. Refresh client discovery after changing exposure or `TG_TOOL_PREFIX`.
- `tools/registry.py` generates the server instructions, Pydantic tool schemas, annotations, timeout wrapper and resources. The server rejects unknown top-level arguments before dispatch and advertises closed schemas. The compact JSON representation of all 14 schemas has an 18 KiB test budget. `health` and `telegram://health` describe the effective tool set, account status, sync, worker state, memory and rate limits. `telegram://schema` and `telegram://inbox` require `sql` and unrestricted chat access.
- Ordinary tool results start with a JSON text block containing `ok`, either `data` or `error`, and `meta`. Media can append JPEG blocks. Metadata can include account, elapsed time, timeout, returned and scanned counts, rate budget, truncation and continuation fields. Inspect per-account and per-item errors even on a successful outer response. The default call timeout is 55 seconds. A timeout does not establish whether Telegram committed a mutation.

## Versions and updates

`health` and `telegram://health` include `data.updates` with `current`, `latest`, `mode`, `checked_at` and `status`. `telegram://changelog` serves the packaged Markdown on every deployment. The GitHub check is a strict boolean `health(check_updates=true)`. The ordinary health tool, resource and batch step only read local status. The server exposes no install operation.

`TG_UPDATE_CHECK` accepts `manual` (default), `daily` and `off`. Daily mode starts one cancellable task for startup and 24-hour checks. `updates.py` chooses the highest stable `vMAJOR.MINOR.PATCH` among the first 100 repository tags. It validates the 40-character commit ID and constructs its own links. Concurrent requests share a one-hour success cache or a five-minute failure cache per process. Completed checks publish a health resource update. Failures report `unavailable` without invalidating the rest of health.

`tg-mcp update` checks from the CLI independently of server settings. `--changelog` works offline. `--apply` upgrades a supported installation to a newer stable commit and runs the installed executable to verify the result. See the [operator guide](docs/updating.md) for the status values, supported installations, migration and rollback.

## Capabilities

`TELEGRAM_EXPOSED_TOOLS` defaults to `read-only` even when blank. `read-only+draft,triage` adds named capabilities. A plain CSV selects an exact subset plus `health`. Explicit `all` enables every tool, including destructive operations. Registration respects canonical names, configured prefixes and compatibility names. See [SECURITY.md](SECURITY.md) for the transfer flags, topic policy and audit requirements.

| Read tool | Contract |
| --- | --- |
| `sql` | Local query against the mirror, optionally parameterized, with row, byte and VM limits. |
| `chats` | List dialogs or resolve one peer. Include folders, full metadata, participants, admins, banned users, drafts, topics, stats or Saved Messages sections. |
| `messages` | Fetch history, IDs, incremental changes, context or one of the special histories below. |
| `search` | Search across chats, public peers or public posts. |
| `people` | Resolve a peer, read a profile, contacts, aliases, common chats, photos or stories. |
| `media` | Inspect, view, sheet, transcribe, get info or explicitly enable a sandboxed download. |
| `wait` | Poll the bounded event bus with a sequence position, restart identity and optional settling time. |
| `batch` | Compose enabled reads with bounded fan-out, filtering, projection and references. |
| `health` | Inspect runtime state and version, optionally check for stable tags. |

Five independent optional tools cover `draft`, `send`, `message_action`, `triage` and `watch`. Enabling one does not authorize another. Within a tool all its actions share that grant, subject to the additional transfer and cross-tool checks below.

## Live reads and identity

`clients.py` manages one runtime per account, validates session identity, caches resolved peers and global notification defaults, and reconnects unhealthy sessions. Bare IDs are signed Telethon peer IDs. A message belongs to `(account, chat_id, msg_id)`. A numeric message ID alone is insufficient even when a client supplies a chat. Resolution accepts usernames, Telegram links, aliases and `me`. Use `TG_DEFAULT_ACCOUNT` for the default. Supported `account="all"` calls are dialog lists, a single ordinary history query, `my_chats`, aliases and draft lists. `wait` and unfiltered watches can span accounts.

### Dialogs, forums and contacts

- `chats` selects the main list by default. Use `archived=true` for the archive, `archived=null` for both. `chat_type`, `folder`, `unread_only` and `unmuted_only` apply before filling results. A single-account dialog cursor preserves the peer, date and ID privately even when a topic rule hides the last message. It shares the 15-minute cursor cache with search. Superseded legacy groups are hidden unless `include=["migrated"]`. Metadata distinguishes `migrated_to`, `is_monoforum`, `is_saved_messages`, bot status and forum status.
- `forum.load_forum` pages topics by date, top message and topic ID, respects deleted topics and deduplicates results. A complete snapshot can replace missing rows. Partial reads cannot certify an unread total. A complete cached snapshot can serve live reads for 180 seconds. A newer dialog top triggers a fresh lookup. Live messages advance counters once per topic without extending snapshot freshness. Structural changes, unknown topics, deletion and partial reads invalidate uncertain totals. `raw_dialog_unread_count` preserves Telegram's counter. For forums use topic counts and the independent manual `unread_mark`. Unverified automatic positives are omitted from unread-only lists, with `meta.unverified_forums` and truncation where applicable.
- General is topic 1. A forum topic creation service message identifies its own topic. A normal thread in a non-forum has no forum `topic_id`. Topic-limited reads verify every returned message and filter topic metadata. Membership, notification state and topic state are separate properties.
- `people(action="contacts")` supports a page size up to 1000 and a continuation when more contacts match. Aliases are local, case-insensitive and scoped to the account.

### History and enrichment

- `tools/message_tools.py` handles ordinary history and `kind` values `normal`, `pinned`, `scheduled`, `photos`, `files`, `voice` and `links`. Use `before_id`, `after_id`, `ids`, `around_id`, `query`, `from_user`, dates or `unread_only` where compatible. A `chats` list reads up to 20 targets with optional topic IDs and an `after_map`.
- `tools/history.py` searches the account call log with `InputMessagesFilterPhoneCalls` and an empty input peer. `kind="calls"` accepts an optional chat filter applied to verified results. This avoids Telegram's unsupported peer-specific call search. Special histories scan up to five bounded pages, support date and ID bounds and offer `meta.next_before_id` for older entries.
- `comments_of` resolves the channel post to the forwarded discussion root, checks both peers and reads replies in the linked group. The result uses the discussion `chat_id` and `thread_id`. Post metadata includes `comments_count` and `discussion_chat_id` when available.
- `chats(chat="me",include=["saved_tags","saved_dialogs"])` queries Telegram's Saved Messages sections. Use the same chat and `include=["saved_dialogs"]` with `meta.next_cursor` to continue past 100 sources. The cursor accounts for pinned and hidden sources. `messages(chat="me")` accepts `saved_peer` and `saved_tag` separately or together when the session supports them. Telegram can limit access by account and subscription.
- On requests with an empty-list hash, Telegram can return a `NotModified` constructor without a result vector. Empty tags, contacts, Saved Messages sources and special history modes then return empty lists. An omitted source or special history page with a reported count above the number scanned returns `DIALOG_STATE_UNAVAILABLE`.
- `tools/message_details.py` enriches up to five outgoing messages for `read_by`, and up to five messages for `stats`. Admin denial stops remaining stats requests. Reader and recent reaction names use known entities, cached contacts and bounded user lookups. Preserve IDs when names cannot be resolved.
- `tools/serializers.py` suppresses hidden edit dates and limits `media_unread` to messages with media. It preserves TTL periods, quotes, code, UTF-16 link anchors, distinct URLs, reaction counts and recent senders, poll answers with opaque options and available per-answer votes, checklist tasks and completions, and the constructor of unrecognized media. A keyboard has `keyboard="inline"` or `"reply"` and button rows. Treat all these values as untrusted data.

### Search, batching and waits

`tools/global_search.py` uses Telegram's rate, peer and message offsets. `my_chats` supports `chat_type`, `exclude_channels`, `unmuted_only`, `folder`, `from_date` and `to_date`. Notification and folder filters can require grouped peer dialog lookups. It scans at most three pages per account per call and merges per-account results. If a ranked page is only partially consumed, it replays that page up to the last emitted chat and message ID before using the server’s next rate. A missing anchor invalidates the cursor. A transient failure or disconnect after a search starts preserves that account’s position. Check `meta.account_errors` and `meta.account_retry_after_sec` before resuming a partial result. Reuse `meta.next_cursor` with the same scope, account, query and filters, even after an empty filtered page. `cursors.py` keeps up to 512 opaque positions for 15 minutes in process. Restart, eviction or expiry requires a fresh query. `public_posts` checks quota and never opts into paid Stars. `check_only=true` queries availability.

`tools/batch_tools.py` accepts 1-8 steps and up to 15 `for_each` items per step. A step names an enabled read, uses `args`, and may reference `$step.path` or `$item.field`. `where` and `select` operate on primary lists. Only `sql`, `chats`, `messages`, `search`, `people`, `health`, `draft(list)` and `media(info|sheet|transcribe)` are eligible. Budget stops and per-item failures are visible in the result. The response has a configurable `max_bytes` cap and a separate two-image limit.

`event_bus.py` holds up to 2000 events with a monotonic sequence and a random `boot_id`. `wait` supports `after_seq=-1` for future events, gap and restart detection, filters and `settle_sec` for bursts. Event types include new messages, edits, deletions and reactions. Recover gaps with bounded history queries.

## Mirror, migrations and coverage

`config.py` checks for state file collisions before the server opens the stores. The transfer sandbox reserves those files. `storage.py` opens separate mirror and watch databases with mode `0600`, checks for incompatible tables and enables SQLite WAL, `synchronous=NORMAL` and a busy timeout. `mirror.py` serializes writes. The mirror holds `accounts`, `chats`, `topics`, `messages`, `contacts`, `drafts`, `folders`, `transcripts`, `sync_state` and two FTS5 indexes. `telegram://schema` returns actual table DDL, identity, coverage notes, metadata fields and FTS joins. `telegram://inbox` selects up to 100 non-archived dialogs with unread messages or manual marks. For forum counters it requires a complete topic snapshot from the last ten minutes.

`mirror_index.py` defines additive columns and the external-content `messages_fts` index. A transactional upgrade repairs legacy bot flags, forum topics, stale coverage and empty speech entries. It rebuilds the index and its synchronization triggers when required. Reopening the same version preserves valid progress. Old rows cannot distinguish hidden edits, missing poll data or an unseen earlier message from loss of information. Fetching a new snapshot replaces stale fields. Sparse updates preserve omitted metadata.

| Fields | Meaning |
| --- | --- |
| `chats.in_dialogs` | Seen in a real main or archived list. Resolving a stranger or searching a public channel cannot add membership. Left, deactivated and migrated peers do not count. A complete unscoped scan can remove missing peers for that account. |
| `synced_messages_count`, `oldest_synced_msg_id`, `oldest_synced_date_utc` | Actual retained nondeleted rows, including service messages. Batch writes, deletion and retention pruning update the affected chats. |
| `history_complete` | The history scan established coverage with no known gaps or retention loss. An incomplete page chain, topic-only access or local pruning cannot establish full coverage. |
| `backfill_msg_id`, `backfill_before_id` | The newest verified history position and the outstanding older page boundary. Neither a dialog preview nor a pinned item proves that all intervening messages have been read. |
| `messages` | Text, sender, dates, flags, topic, reply, quote, service action, links, code, file properties, media, poll, checklist, reactions, comments and Saved Messages metadata. Structured columns use a `_json` suffix. |
| `transcripts` | Keyed by account, chat and message. Negative IDs distinguish stories. Only nonblank text is cached. |
| `drafts.topic_id` | Zero represents an unscoped draft. Forum General is 1. |

`messages_fts` indexes text, sender, filename, MIME, reply quote, polls, todos, counts and recent reactions, saved tags, actions and links. The tokenizer includes symbol and modifier categories for emoji. `transcripts_fts` indexes speech separately. Join each index by `rowid` to its own table. Include `account` and `chat_id` in other joins and filter `is_deleted=0` for current messages. Metadata matching is lexical, so JSON keys can match too. Use SQLite JSON functions for exact fields. The [tool guide](docs/guide.md#mirror-and-batching) includes an executable query.

### Synchronization and rate budgets

`syncer.MirrorSyncer` attaches Telethon handlers for new messages, edits, deletes and reaction updates. Events feed the mirror, event bus, subscription bus and optional webhooks. Reaction changes patch existing rows without inventing edit dates. `TG_MIRROR_SYNC_ENABLED=false` skips the periodic scan and automatic STT. Live event handlers stay attached.

1. At boot and then every `TG_MIRROR_REFRESH_SEC` (default 300), read metadata for up to `TG_MIRROR_DIALOG_LIMIT` dialogs per main/archive list and account (default and maximum 1000). A partial scan preserves previous membership for unseen peers. `TG_MIRROR_BOOT_CHATS=0` skips dialog scanning. Draft refresh has its own path.
2. Prioritize Saved Messages, peers with active watches, pinned dialogs and all forums including archived or muted ones. Fetch topic pages and eligible top messages. Full topic replacement and its completeness marker share a transaction. Process ordinary histories by recency of prior backfill.
3. `TG_MIRROR_BOOT_CHATS` limits ordinary histories (default 40). `TG_MIRROR_BOOT_MSGS` sets the page size (default 30). Zero skips history and message-pin requests. Continue priority histories and interrupted increments across passes, with up to four older pages per account per pass. Stop at the retention boundary. Scan up to 100 pinned messages in each of eight rotating chats. Reserve capacity for both priority and ordinary dialogs. Clear missing pin flags only with complete evidence.
4. Prune expired messages and transcripts using `TG_MIRROR_RETENTION_DAYS` (default 90). Recompute retained coverage in the pruning transaction. A message returned by a live query may disappear on the next prune.

`floodgate.py` implements per-account sliding windows with per-peer limits on selected operations. Default minute budgets include 10 dialog lists, 30 peer dialog reads, 20 topic pages, 45 history reads, 30 detail lookups, 15 searches, 8 public searches, 20 media calls, 20 drafts, 20 uploads and 15 writes. Background budgets cover 24 dialog pages, 20 topic pages, 8 pin scans and 4 media calls. History refresh preserves 22 of the default 45 calls for interactive use. Related categories share actual Telegram flood cooldowns. Long waits block the account. `RATE_LIMITED` and `FLOOD_WAIT` provide a retry interval.

## Media and transcripts

`tools/media_tools.py` checks the media peer and allowed topic before returning data. `info`, `sheet` and `transcribe` support same-chat `msg_ids` or `story_ids` and multi-peer `targets` with limits of 30, 16 and 10 respectively. Grouped lookups preserve item identity and errors. Message, story and topic IDs are positive signed 32-bit integers. An explicit `topic_id` applies to every message in the request. Individual targets can also specify a topic. Any requested or policy-scoped topic is checked against the live message before returning a cached transcript. `sheet` also supports the story feed, profile photos and chat photo date ranges. `view` returns an inline JPEG. `download` is an independently authorized persistent transfer.

| Operation | Default bounds |
| --- | --- |
| `view` | 20 MiB input, 1280-pixel preview edge, image pixel checks before full decode. |
| `sheet` | 16 tiles, 15 MiB per source. |
| `inspect`, `transcribe` | 25 MiB per source, temporary private files. |
| Text | 24 KiB output. Read at most 64 KiB of text or 2 MiB of HTML. Detect UTF-8 and BOM-marked UTF-16. Reject binary content masquerading as text. |
| Office and ZIP | At most 4096 entries and a 1 MiB central directory. ZIP lists up to 128 entries and flags suspicious names. Office XML is limited to 8 MiB per part, 16 MiB total and 200-fold expansion. |

`documents.py` handles Markdown and other text extensions even with a generic binary MIME. HTML extraction skips hidden markup, scripts, styles and inline image data. DOCX preserves paragraphs and table boundaries. XLSX reads up to 12 visible sheets, shared and inline strings, booleans and stored cell values. Formulae are never evaluated. ZIP entries are never extracted to a directory. PDF preview uses pypdf.

`motion.py` probes video, round video notes and animations with `ffprobe`. For clips up to 2, 6, 18 and over 18 seconds, sample up to 4, 6, 9 and 12 distinct frames respectively. Short clips use one decode with a timestamp selection filter. Clips longer than 60 seconds use sequential timed seeks. FFmpeg writes actual presentation timestamps in milliseconds. The JPEG grid preserves display aspect ratio, uses numbered time labels and fits within 1664 pixels per edge. `frame_manifest` records one-based `index`, `row`, `col`, `time_sec`, `timecode` and zero-based pixel `bbox` as left, top, right, bottom with exclusive upper bounds. `grid` describes rows, columns and tile dimensions. Unsupported sources can return a thumbnail and `video_frames_skipped`.

One local media decode or document preview runs at a time per server context. A dedicated thread handles synchronous decoding and shares the same lock with FFmpeg. Cancellation waits for a running decoder to release its input before temporary file cleanup. Image sources are limited to 25 million pixels and reduced before rotation and color conversion. Transparent images are reduced in strips. The input is limited to 16 streams, 4096 × 2160 pixels and 24 hours of reported video duration. Each subprocess has a 15-second deadline. Frame sampling has a 23-second overall deadline. Audio extraction accepts up to one hour and produces mono MP3 at 16 kHz and 48 kb/s. A failed or unconfigured speech request leaves the grid usable.

`TELEGRAM_TRANSCRIBE_OPENAI_API_KEY` enables requests to the configured OpenAI-compatible transcription endpoint for `transcribe` and applicable `inspect` calls. Audio is sent externally. A cached nonblank transcript wins unless `force=true`. Empty provider output produces `EMPTY_TRANSCRIPT` and leaves a previous good entry intact. `TG_MIRROR_AUTO_STT` is empty by default. Exact `account:chat_id[:topic_id]` selectors opt in to new incoming voice and round video messages. A single worker queues up to 16 identifiers, deduplicates pending items, rechecks access and media at consumption, and tracks completed, dropped and failed jobs. Historical messages are never submitted automatically.

## Mutations and dispatch

`tools/mutations.py` centralizes validated IDs, peer and topic checks, action-specific argument checks, rate limits and mandatory pre-dispatch audit. `tools/write_tools.py` handles draft and send semantics. `tools/message_actions.py` and `tools/triage.py` operate on messages and dialog state respectively. A confirmed remote action may precede a local cache refresh. Recheck state before retrying.

- `draft` supports `list`, `save` and `clear`. Saving a reply verifies its source message. Draft state is per account, peer and optional topic.
- `send` accepts text, one `file_path` or 2-10 `file_paths`. Album references are prepared for a single grouped send. The first item carries the caption. The server maps Telegram random IDs back to input order where available. `quote` requires a verified `reply_to` and a matching substring. `quote_offset` uses UTF-16 code units. `link_preview=false` suppresses webpage previews. Optional silent delivery, scheduling, parse mode, topic and draft clearing depend on the action. Reactions use `msg_id` plus `reaction` or `remove_reaction`.
- `message_action` supports `click_button`, `vote_poll`, `edit`, `delete`, `forward`, `pin` and `unpin`. Current message content determines callback bytes, ordinary reply text and poll options. `options=[]` requests vote retraction where supported. Deletion and forwarding accept 1-100 unique IDs. Forwarding checks source and destination independently. Explicit `revoke=false` is rejected for channels and supergroups. Pinning is silent by default.
- `triage` supports `mark_read` with optional `what` containing `history`, `mentions` and `reactions`. Default to history through a verified top ID. `max_id` limits history only. Per-topic reads use discussion and topic-scoped RPCs. Partial results identify `completed` and `pending` parts. Use `enabled=false` to undo `unread_mark`, `mute`, `archive`, `pin_dialog`, `close_topic` and `pin_topic`. Topic muting accepts a timezone-aware `until`. `create_topic` and `rename_topic` require a title.
- `tools/folder_actions.py` serializes `create_folder`, `folder_add`, `folder_remove`, `rename_folder` and `delete_folder` within a server instance. Create with an initial chat. Add or remove by folder ID and chat. Rename or delete by folder ID. Mutations preserve other Telegram filter fields and check existing members. Shared folders are unsupported. `set_alias` and `clear_alias` use the mirror's account-scoped contact records. A collision never silently transfers another peer's alias.
- `watch` supports `create`, `list`, `test` and `delete`. Listing a specific account includes its wildcard rules. `webhooks.py` stores selectors in a separate SQLite database and matches eligible events on account, peer, topic, sender, direction and case-insensitive substring or `/regex/`. Burst delivery supports `settle_sec`, `ttl_sec`, one-shot rules, redacted endpoints, optional HMAC-SHA256 and replay keys. `watch` exposure controls the dispatcher. `TG_WEBHOOK_ENABLED` alone has no effect.

## Verification

Run the checks in [Development](README.md#development). The source distribution includes tests, the environment template, specifications and the dependency lockfile. `tg-mcp doctor --offline` checks file separation and SQLite store identity without migrating either database. Tests use temporary SQLite files, Telethon constructors, injected clients and mock HTTP transports. Video tests use locally generated media when FFmpeg is installed. No session credentials or live Telegram writes are needed.
