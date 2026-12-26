# Changelog

Each stable version has a `vMAJOR.MINOR.PATCH` Git tag. Dates follow the maintainer's local calendar.

## 2.0.0 (2026-12-26)

### Gramgrep

- Renamed the project from `tg-mcp` to **Gramgrep**. Home: [github.com/kxddry/gramgrep](https://github.com/kxddry/gramgrep) and [ivakudry.me/gramgrep](https://ivakudry.me/gramgrep). The package, CLI command, uv tool and default config folder (`~/.config/gramgrep`) now use the new name.
- `TG_*` environment variables keep their names. A 1.x configuration can still be passed with `--env-file`; existing `tg-mcp` tool installs remain separate.
- Positioning and onboarding: `grep your Telegram` — search chats, forum topics, voice transcripts, video frames and attachments across accounts, with a local SQLite FTS5 mirror, batch reads and read-only defaults. Added install prerequisites, a health-check step, manual configuration, FAQ, `llms.txt`, social preview artwork and `server.json` for the official MCP Registry (not yet published).

## 1.7.0 (2026-12-24)

### One command for setup and removal

Run the [installer](https://github.com/kxddry/tg-mcp#install) from any folder on Windows, macOS or Linux. It handles uv and Python, installs the stable archive without requiring Git, and verifies the launcher. Repeat the same command to resume setup or uninstall. Removing the tool keeps your Telegram sessions, configuration and message history.

### Connect your MCP client

- Sign in with a phone code or scan the QR code in the terminal. `tg-mcp setup` checks your files offline before offering to register the client.
- Choose from 28 clients supported by [add-mcp](https://github.com/neon-solutions/add-mcp) or use the dedicated T3 Code integration. T3 Code requires browser approval with Full access. Setup requests revocation when it finishes.
- Use `tg-mcp setup --list-clients`, `--connect codex` or `--disconnect codex` to manage individual connections. Setup leaves conflicting entries untouched. Uninstall only cleans up matching entries it created.
- For a shared local HTTP server, registered clients launch a stdio proxy. The bearer token stays in your private environment file.

### Upgrading

[Back up your data](https://github.com/kxddry/tg-mcp/blob/v1.7.0/docs/updating.md#before-installing), disconnect stdio clients, then run `tg-mcp update --apply` and `tg-mcp setup`. Stop HTTP servers on 1.6.0 or earlier before updating. Existing manual client registrations stay in place.

## 1.6.1 (2026-12-24)

### Upgrading from 1.6.0

**Stop the server yourself for this upgrade.** [Back up your data](https://github.com/kxddry/tg-mcp/blob/v1.6.1/docs/updating.md#before-installing), run `tg-mcp update --apply`, then start the server again. The restart prompt works on subsequent upgrades once both the server and updater run 1.6.1 or later.

### Standalone HTTP servers

- When a newer release is available, `tg-mcp update --apply` checks the release, shuts down the running server and verifies the installed version. At `Launch the server now? [Y/n]`, press Enter to restart in the background with the same working directory, environment file, host, port and log level.
- Use `--restart` to skip the prompt or `--no-restart` to leave the server stopped. Scripts and `--json` restart a previously running server by default. An idle installation stays idle.
- Run `tg-mcp stop` to shut down a standalone HTTP server. The updater leaves multiple instances, stdio clients and managed services under their owners' control. See the [restart guide](https://github.com/kxddry/tg-mcp/blob/v1.6.1/docs/updating.md#restart-a-standalone-http-server).

## 1.6.0 (2026-12-24)

### Windows support

- Install from Windows PowerShell 5.1 or PowerShell 7 with Git for Windows. The [PowerShell installer](https://github.com/kxddry/tg-mcp/blob/main/install.ps1) sets up uv and Python 3.13, then walks you through Telegram login. macOS and Linux have a [Bash installer](https://github.com/kxddry/tg-mcp/blob/main/install.sh).
- Run stdio and HTTP clients natively on Windows. The server handles UTF-8 paths, creates private configuration directories and checks file handles before uploads and downloads. Use local NTFS storage for transfers and audit logs.

### Updating

- [Back up your data](https://github.com/kxddry/tg-mcp/blob/main/docs/updating.md#before-installing) and stop the server. From 1.6.0 onward, `tg-mcp update --apply` installs the latest stable release on Windows, macOS and Linux and checks the installed version before returning. Reconnect your client after the upgrade.
- **Windows preview users** can [run the PowerShell installer again](https://github.com/kxddry/tg-mcp#install) once to move to stable. It recognizes the original preview and keeps the existing configuration and Telegram session.
- No database migration or permission changes are required when upgrading from 1.5.0.

The [README](https://github.com/kxddry/tg-mcp#readme) now includes a reproducible agent workflow and a [token comparison](https://github.com/kxddry/tg-mcp/tree/v1.6.0/benchmarks) with three other Telegram MCP servers.

## 1.5.0 (2026-12-24)

### Before you upgrade

- **Check event filters.** `wait` and `watch` now default to new messages only. Existing watches also migrate to `["new"]`. To keep receiving reactions, recreate those watches with `kinds=["new","reaction"]`. For all event types, pass `kinds=["new","edit","delete","reaction"]`.
- **Review access to `triage`.** Existing grants, including `all`, now allow joining and leaving chats and blocking or unblocking users and bots. The default read-only policy still excludes these actions.
- Back up the mirror and watch databases before restarting. The first start adds transcript source fields and watch filters in place. Refresh your MCP client's tool list after restarting. See the [upgrade guide](https://github.com/kxddry/tg-mcp/blob/main/docs/updating.md).

### Voice transcripts

- Set `TELEGRAM_TRANSCRIBE_ON_READ=true` to read voice notes as text in `messages` on Premium accounts. This requires `messages` and `media`. It uses Telegram directly, without a provider key or audio download. Up to five uncached voice notes share a five-second window per call.
- Each message returns at most one transcript. Add `include=["transcript_source"]` to see its origin. Set `TELEGRAM_INCLUDE_TRANSCRIPTS=false` to omit speech entirely from history reads.
- Telegram and external transcripts can coexist for the same recording. Late Telegram results preserve provider timestamps. `TELEGRAM_TRANSCRIBE_PRIORITY` selects `external` (default) or `telegram` when both are cached. A single result is reused under either preference. See [speech settings](https://github.com/kxddry/tg-mcp/blob/main/docs/guide.md#optional-speech-recognition).

### Chat management

- Use `triage` to join a channel or supergroup, follow an invite link, leave a group or channel, or block and unblock a user or bot. Joining via invite requires unrestricted chat access. Leaving keeps chat history intact.

## 1.4.0 (2026-12-15)

### Before you upgrade

- Back up your SQLite mirror and refresh MCP tool discovery after restarting. Two nullable transcript columns are added in place. Existing history, text search and permissions stay intact.
- Automatic video overviews now vary in size. Set `frames=2..16` to request evenly spaced samples. A static scene may need only two tiles in the default view.
- Timed speech is opt-in. If the regular transcription model lacks timestamps, set `TELEGRAM_TRANSCRIBE_TIMED_MODEL` for the same provider. A request for missing timestamps can upload audio again. Ordinary and background transcription keep their current model.

### Added

- Open a video, round video note or animation as a scene-aware grid. Follow any tile's `time_sec` with `at_sec` for a single frame up to 2560 pixels. Use `start_sec` and `end_sec` to examine a short interval. Long clips use bounded seeks.
- Request `timestamps=true` on a full `inspect` or `transcribe` call for speech segments. Follow-up visual requests include overlapping cached speech when available.
- Repeat an inspection using a five-minute, 8 MiB in-memory JPEG cache. `health` reports its usage and the configured timestamp model.
- Send one OGG/Opus recording as a Telegram voice note with `send(voice_note=true, file_path=...)` under existing file-send permissions.

### Fixed

- Variable frame rates and late-starting tracks keep their true positions, including the final frame. Precise manifest timestamps round-trip to the same still.
- New transcript entries track the Telegram document so a replaced attachment cannot reuse its predecessor's speech. Empty or invalid timed responses preserve existing transcripts.

### Security

- A window, explicit frame count or single-frame request never sends audio to a speech provider. Every JPEG cache hit still requires a live target and topic check.
- Voice waveform extraction uses the authorized upload descriptor and a bounded FFmpeg process. It keeps raw audio samples out of Python.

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

[Compare 1.3.1 to 1.4.0](https://github.com/kxddry/tg-mcp/compare/v1.3.1...v1.4.0) · [Compare 1.3.0 to 1.3.1](https://github.com/kxddry/tg-mcp/compare/v1.3.0...v1.3.1) · [Compare 1.2.0 to 1.3.0](https://github.com/kxddry/tg-mcp/compare/v1.2.0...v1.3.0) · [Compare 1.1.0 to 1.2.0](https://github.com/kxddry/tg-mcp/compare/v1.1.0...v1.2.0) · [First release](https://github.com/kxddry/tg-mcp/tree/v1.1.0)
