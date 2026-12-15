# Changelog

Each stable version has a `vMAJOR.MINOR.PATCH` Git tag. Dates follow the maintainer's local calendar.

## 1.3.1 (2026-12-15)

### Fixed

- Asking for Saved Messages tags on an account with no tags now returns `saved_tags: []`. The same call can still return source chats and their next cursor.
- Empty contacts, Saved Messages sources and call histories handle Telegram's `NotModified` replies. If Telegram reports more sources or messages but omits their contents, the server reports `DIALOG_STATE_UNAVAILABLE` so clients can distinguish missing data from an empty page.

This patch keeps the 1.3.0 permissions and database schema. Users upgrading from 1.2 should also review the 1.3.0 migration notes below.

## 1.3.0 (2026-12-15)

### Before you upgrade

- **Review `TELEGRAM_EXPOSED_TOOLS`.** Unset or empty now means `read-only`. Explicit `all` grants new actions, including deletion, forwarding, voting and dialog changes. Use `read-only+draft` to let an agent prepare replies for review.
- Enable `watch` by name to resume webhook delivery. `TG_WEBHOOK_ENABLED` alone no longer starts the dispatcher. Stored rules survive the upgrade.
- Stop the server and back up the mirror before the first start. The upgrade repairs legacy rows and rebuilds the full-text index. Dialog membership needs a complete scan. Missing metadata returns as messages are fetched again.
- Tool calls now reject unknown arguments. Check your client's tool list after restarting. Keep one process per Telegram session.

### Added

- Search across accounts with filters and cursors. Read channel comments, Saved Messages tags and source chats. Follow migrated groups and distinguish forums, monoforums and Saved Messages.
- Inspect video notes, videos and animations as timestamped contact sheets with a frame manifest. Extract speech from the audio track when configured. Preview DOCX, XLSX, ZIP contents, HTML and Markdown.
- Search filenames, polls, checklists, replies, reactions and saved tags in SQLite. Sync prioritizes Saved Messages, pinned and watched dialogs, forums and pinned messages. Background speech recognition is opt-in per chat or topic.
- Send albums, quote replies, control link previews and add or remove reactions. Use `message_action` for current buttons, poll votes, edits, forwarding, pins and deletion. Use `triage` for read state, notifications, folders, forum topics and aliases.
- Receive reaction events through `wait` and `watch`. Inspect keyboard types, per-option votes, recent reactors and readers where Telegram provides them.
- Check stable versions with `health(check_updates=true)` or `tg-mcp update`. Read these notes at `telegram://changelog`. Only the local CLI can install an update.

### Fixed

- Call history works with and without a peer. Reaction-only updates no longer look like edits. Text messages lose spurious media flags. Link extraction deduplicates results and skips bare IPv4 addresses and filenames.
- Service messages keep TTL periods. Unknown media keeps its type. Incoming messages skip reader lookups and missing admin rights stop repeated stats calls.
- Forum unread counts use topic state. Background scans and individual chat lookups preserve the dialog-list budget. Contacts paginate past 100. Watch listings respect the selected account.
- Mirror counts follow pruning and deletion. Membership excludes resolved strangers and left channels. General uses topic 1, non-forum messages clear stray topic IDs, and service actions survive indexing.
- Batched media metadata accepts message IDs. Empty speech results no longer poison the transcript cache. One decoder limits peak memory during concurrent inspections.

### Security

- Recheck both ends of a forward, the selected topic, current bot buttons and file boundaries. Audit sensitive operations before dispatch. Reserve sessions, databases, configuration and audit files from transfers.
- A chat allowlist removes unrestricted SQL, schema and inbox access. Cursor state stays in the server process and expires after 15 minutes.

## 1.2.0 (2026-12-15)

- Tool names now omit the `tg_` prefix. Set `TG_TOOL_PREFIX=tg_` for clients with a flat namespace.
- The configured prefix applies to discovery, instructions, diagnostics and batching. Existing tool allowlists and batch steps still accept legacy names.

## 1.1.0 (2026-12-15)

- First public release. Connect multiple Telegram user accounts over stdio or Streamable HTTP. Set up sessions with `init`, check them with `doctor` and generate client snippets with `config`.
- Read live dialogs, messages, profiles, stories and media. Query a local SQLite FTS5 mirror, run read pipelines and subscribe to inbox changes.
- Manage drafts, send messages and deliver signed webhook events with chat and file access controls.

[Compare 1.3.0 to 1.3.1](https://github.com/kxddry/tg-mcp/compare/v1.3.0...v1.3.1) · [Compare 1.2.0 to 1.3.0](https://github.com/kxddry/tg-mcp/compare/v1.2.0...v1.3.0) · [Compare 1.1.0 to 1.2.0](https://github.com/kxddry/tg-mcp/compare/v1.1.0...v1.2.0) · [First release](https://github.com/kxddry/tg-mcp/tree/v1.1.0)
