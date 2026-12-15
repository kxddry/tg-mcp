# tg-mcp

[![CI](https://github.com/kxddry/tg-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/kxddry/tg-mcp/actions/workflows/ci.yml)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)](https://www.python.org/downloads/)
[![MCP 2026-07-28](https://img.shields.io/badge/MCP-2026--07--28-brightgreen.svg)](https://modelcontextprotocol.io/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Telegram MCP server for one or more user accounts. Nine tools read live MTProto data and a local SQLite + FTS5 mirror. Five optional tools manage drafts, sending, existing messages, dialog state and webhooks. The server supports Streamable HTTP and stdio with the MCP Python SDK v2.

## Upgrading from 1.2

**Review `TELEGRAM_EXPOSED_TOOLS` before starting the new version.** An absent or empty value now selects `read-only`. An explicit `all` enables all 14 tools, including deletion, forwarding, button clicks, voting and dialog changes. The old `TG_WEBHOOK_ENABLED` flag cannot enable `watch`. Existing watches stay on disk while the dispatcher is disabled.

Back up the mirror with SQLite's backup API before upgrading. The first open migrates columns, repairs known inconsistencies and rebuilds the message index in a transaction. The first complete dialog scan establishes membership. History coverage is initially conservative. Telegram metadata missing from old rows is recovered when those messages are fetched again. The server does not guess whether an old edit timestamp was a reaction.

## Setup

Use Python 3.13 or later with [uv](https://docs.astral.sh/uv/), Telegram API credentials from [my.telegram.org](https://my.telegram.org/apps), and an unused Telegram session per account. Install `ffmpeg` and `ffprobe` on the server for video grids and audio extraction. The Docker image includes both.

```bash
git clone https://github.com/kxddry/tg-mcp.git
cd tg-mcp
uv sync --locked
uv run tg-mcp init
uv run tg-mcp doctor --offline
uv run tg-mcp config
```

For a standalone installation use `uv tool install git+https://github.com/kxddry/tg-mcp` and call `tg-mcp` directly. For manual setup copy [.env.example](.env.example) to `.env`, restrict permissions to `0600` and configure the account and credentials. `doctor --offline` checks dependencies, sessions, path conflicts, SQLite integrity and database roles. Running `doctor` without `--offline` can contact Telegram. Keep one process per session file.

```bash
uv run tg-mcp --transport http --host 127.0.0.1 --port 8765 --env-file .env
```

Connect the client to `http://127.0.0.1:8765/mcp`. Set `TELEGRAM_MCP_HTTP_TOKEN` for Bearer authentication. `/healthz` is a minimal process probe. For a stdio client, use `uv run tg-mcp --transport stdio --env-file .env`.

## Choose capabilities

Start with `TELEGRAM_EXPOSED_TOOLS=read-only`. Add capabilities by name, for example `read-only+draft,triage`. An explicit CSV such as `chats,messages,search` selects just those tools plus `health`. `TG_TOOL_PREFIX=tg_` exposes `tg_chats`, `tg_messages`, etc. Use `health` to check actual exposure, connected accounts, sync status, rate budgets, transcription and memory.

| Tool | What to use it for |
| --- | --- |
| `sql` | Local read-only joins and FTS5. Disabled under a chat allowlist. |
| `chats` | List dialogs or inspect one chat, forum topics, folders, drafts, members, stats and Saved Messages. |
| `messages` | Live history, message IDs, context, calls, channel comments, Saved Messages or a batch of chats. |
| `search` | Filtered and paged `my_chats`, `public_chats` and quota-checked `public_posts`. |
| `people` | Resolve peers and aliases, list contacts, inspect profiles, common chats, photos and stories. |
| `media` | Metadata, JPEGs, contact sheets, document previews, video grids, transcription and optionally downloads. |
| `wait` | Long-poll new messages, edits, deletions and reactions. |
| `batch` | Run up to eight declarative read steps with projections, filters and references. |
| `health` | Inspect runtime state and policy without exposing API keys. |
| `draft` | Opt in to `list`, `save` or `clear` drafts, including forum topics. |
| `send` | Opt in to text, files, albums, replies, quotes, scheduled sends and reactions. |
| `message_action` | Opt in to button clicks, votes, edits, deletion, forwarding and message pins. |
| `triage` | Opt in to read acknowledgements, unread marks, notifications, archive, dialog pins, folders, topics and local aliases. |
| `watch` | Opt in to managing and dispatching persistent message and reaction webhooks. |

`read-only` permits internal cache updates and temporary inspection files. Configure a transcription key only when sending audio to that provider is acceptable. `read-only+media` additionally permits downloads. `send` permits uploads, while the compatibility name `send_message` enables sending without uploads. Both transfer directions require `TELEGRAM_ALLOWED_ROOTS`. Use dedicated transfer directories. Keep separate paths for the mirror, webhook database, sessions, environment and audit log. Startup rejects conflicting paths.

## Live reads

Examples use unprefixed tool names and illustrative peers. `account` selects a configured label. If omitted, most calls use `TG_DEFAULT_ACCOUNT`, then `personal`, `default` or the first discovered account. `account="all"` works for dialog lists, a single ordinary history query across sessions, `search(scope="my_chats")`, `people(action="aliases")` and `draft(action="list")`. `wait` and `watch` cover all accounts by default.

- `chats(unread_only=true,unmuted_only=true,folder="Team")` uses notification defaults and per-topic forum counters. `archived=false` selects the main list, `true` the archive, and `null` both. Manually marked dialogs remain visible. Inspect `meta.unverified_forums` when topic reads are incomplete. For a single account continue with `meta.next_cursor` and the same filters. Search and dialog cursors expire after 15 minutes or a restart. Use `include=["migrated"]` for superseded legacy groups and `migrated_to` to follow the migration.
- `messages(chat=-1001234567890,topic_id=1,after_id=735)` reads General. Use `before_id` to page backwards, `around_id` for context or `ids` for selected messages. `kind` accepts `normal`, `pinned`, `scheduled`, `photos`, `files`, `voice`, `links` and `calls`. `messages(kind="calls")` reads the account call log. Add `chat` to select one peer.
- `messages(chat="@channel",comments_of=54)` resolves the linked discussion. Use the returned group `chat_id` and `thread_id` for message identity. A post may include `comments_count` and `discussion_chat_id`.
- `chats(chat="me",include=["saved_tags","saved_dialogs"])` lists tag reactions and source peers where Telegram permits it. Pass `cursor=meta.next_cursor` to continue the source list. Use `messages(chat="me",saved_peer=123456789,saved_tag="⭐")` with values returned by Telegram. Calls, comments and Saved filters use one account and accept date and ID bounds. Continue with `meta.next_before_id` when available.
- `messages(chat=123456789,include=["buttons","reactions","read_by","stats"])` adds keyboard kind and rows, reaction counts and recent names, readers of up to five outgoing messages, and stats on up to five messages. Telegram restrictions can leave identities unresolved. Poll answers include opaque option tokens, votes and chosen state when available. Checklists retain items and completion data.
- `search(query="contract",account="all",exclude_channels=true,unmuted_only=true,folder="Team",from_date="2026-01-01")` accepts `chat_type` and `to_date` as well. Repeat the same query and filters with `cursor=meta.next_cursor`. Check `meta.account_errors` for partial results and respect `meta.account_retry_after_sec` before continuing. `public_posts` supports `check_only=true` and never authorizes Stars charges.
- `people(action="contacts",limit=300)` supports up to 1000 contacts per page. Follow `meta.next_cursor` until exhausted.

The SDK rejects unknown top-level arguments and invalid types. Tool handlers return `{ok,data|error,meta}`. Check `truncated`, per-item errors and `retry_after_sec` before interpreting partial results. A timeout during a write can follow a successful Telegram operation. Check current state before retrying.

## Inspect media

| Example | Result |
| --- | --- |
| `media(action="info",chat=123456789,msg_ids=[31,32])` | One grouped lookup with per-item metadata or errors. |
| `media(action="sheet",chat="feed")` | Paged contact sheet of stories. Use `chat` with date bounds for chat photos. |
| `media(action="inspect",chat=123456789,msg_id=31)` | A document preview, photo, audio transcript or video grid according to media type. |
| `media(action="transcribe",chat=123456789,msg_id=32,force=true)` | Request fresh speech recognition. Empty results never replace a good cache entry. |

For multiple peers pass `targets=[{"chat":123456789,"msg_id":31},{"chat":"@channel","story_id":9}]`. Caps are 30 items for `info`, 16 for `sheet` and 10 for `transcribe`. Same-chat `msg_ids` and `story_ids` cover these modes. Use `topic_id` on a message target or on the whole request to verify forum membership, including for cached speech.

`inspect` samples videos, round video notes and animations across the timeline. It returns an inline JPEG with printed timestamps plus `grid` and `frame_manifest` containing each frame's position, actual time and pixel bounds. A configured speech service receives a separately extracted mono audio track. Silent videos still produce grids. Missing codecs or oversized videos can produce a thumbnail and a skip reason.

File previews cover PDF, text and code including Markdown sent as `application/octet-stream`, cleaned HTML, DOCX paragraphs and tables, XLSX sheet names and cells, and a ZIP directory listing without extraction. Text previews are limited to 24 KiB. See [the resource limits](SPEC.md#media-and-transcripts).

### Optional speech recognition

Set `TELEGRAM_TRANSCRIBE_OPENAI_API_KEY`, `TELEGRAM_TRANSCRIBE_OPENAI_URL` and `TELEGRAM_TRANSCRIBE_OPENAI_MODEL` for an OpenAI-compatible endpoint. A configured `inspect` can send audio too. Cached transcripts are returned locally. `force=true` bypasses the cache for `inspect` and `transcribe`.

Background speech recognition is off by default. `TG_MIRROR_AUTO_STT=personal:123456789,work:-1001234567890:42` enables it for new incoming voice messages and round video notes in the specified chats or topics. It needs sync, `media`, STT credentials and chat access. It does not process historical messages.

## Mirror and batching

`telegram://health` is always available. When `sql` is enabled and no chat allowlist applies, `telegram://schema` describes the tables, FTS columns, membership and coverage. `telegram://inbox` lists up to 100 unread or manually marked non-archived dialogs. Query the mirror for cross-account questions and use live tools for current state.

Dialog membership and history coverage are independent. `chats.in_dialogs=1` selects actual dialogs, including archived ones. Look at `history_complete`, `synced_messages_count` and `oldest_synced_date_utc` before reporting totals. Retention defaults to 90 days. The syncer prioritizes Saved Messages, watched chats, pinned dialogs and all forums. It rotates message-pin scans and resumes older priority pages within the rate budget.

This `sql` example searches message bodies and metadata, including filenames, polls, checklists, reactions, quotes and saved tags.

```sql
SELECT m.account, c.title, m.msg_id, m.filename, m.date_utc,
       snippet(messages_fts, -1, '[', ']', '...', 12) AS hit,
       c.history_complete
FROM messages_fts
JOIN messages AS m ON m.rowid = messages_fts.rowid
JOIN chats AS c ON c.account = m.account AND c.chat_id = m.chat_id
WHERE messages_fts MATCH '"budget" OR "смета"'
  AND c.in_dialogs = 1 AND m.is_deleted = 0
ORDER BY m.date_utc DESC
LIMIT 20
```

For incremental reads use `messages(chats=[123456789,{"chat":-1001234567890,"topic_id":42}],after_map={"123456789":735})`. A `batch` can select chats and use the result in a second step.

```json
{
  "steps": [
    {
      "id": "unread",
      "tool": "chats",
      "args": {"unread_only": true, "unmuted_only": true, "limit": 5},
      "select": ["id", "title", "unread_count"]
    },
    {
      "id": "recent",
      "tool": "messages",
      "for_each": "$unread.chats",
      "args": {"chat": "$item.id", "unread_only": true, "limit": 10},
      "select": ["id", "date", "sender", "text"]
    }
  ]
}
```

## Optional actions

These examples change state when called with real peers. Enable only the tools authorized for the client. A topic-only allowlist cannot grant a whole-dialog operation. `batch` cannot issue mutations.

| Intent | Example |
| --- | --- |
| Save a draft | `draft(action="save",chat=123456789,text="Thursday works.")` |
| Reply with an exact quote | `send(chat=123456789,reply_to=41,quote="Thursday",text="Yes.",link_preview=false)` |
| Send an album with one caption | `send(chat=123456789,file_paths=["/srv/out/a.jpg","/srv/out/b.jpg"],text="Review")` |
| React or remove a reaction | `send(chat=123456789,msg_id=41,reaction="👍")` or `remove_reaction=true` |
| Press a verified callback | `message_action(action="click_button",chat=123456789,msg_id=41,button="Next")` |
| Vote using a returned option token | `message_action(action="vote_poll",chat=123456789,msg_id=42,options=["0"])` |
| Edit a message | `message_action(action="edit",chat=123456789,msg_id=43,text="Updated",link_preview=false)` |
| Forward to a topic | `message_action(action="forward",chat=123456789,msg_ids=[41,42],to_chat=-1001234567890,to_topic_id=7)` |
| Pin or unpin a message | `message_action(action="pin",chat=123456789,msg_id=41)` or `action="unpin"` |
| Delete messages | `message_action(action="delete",chat=123456789,msg_ids=[41,42],revoke=false)` |
| Read a topic and clear its notifications | `triage(action="mark_read",chat=-1001234567890,topic_id=7,what=["history","mentions","reactions"])` |
| Mark a dialog unread | `triage(action="unread_mark",chat=123456789)` |
| Mute, archive or pin a dialog | `triage(action="mute",chat=123456789)`, `action="archive"` or `action="pin_dialog"` |
| Manage folders | `triage(action="create_folder",chat=123456789,title="Review")` then `folder_add` or `folder_remove` with `chat` and `folder_id`. `rename_folder` and `delete_folder` use `folder_id` without `chat`. |
| Manage topics | `triage(action="create_topic",chat=-1001234567890,title="Review")`. Use `rename_topic`, `close_topic` or `pin_topic` with `topic_id`. |
| Name a chat locally | `triage(action="set_alias",chat=123456789,alias="team")` then `chats(chat="team")`. Remove with `clear_alias`. |

Albums contain 2-10 files. Quote offsets are UTF-16 code units and default to the first match. `clear_draft=true` also requires `draft`. A plain reply-keyboard button also requires `send`. `callback_data` and `callback_hex` select current inline callbacks. `options=[]` retracts a vote where Telegram allows it. Deletion in a channel or supergroup affects everyone. Private deletion defaults to local removal.

Use `enabled=false` to undo a toggle, including reopening a topic. `mute` accepts an optional timezone-aware ISO `until` and can target a topic. `mark_read` defaults to history through the latest verified message. `max_id` limits history only. On partial failure check `error.detail.completed` and `pending`.

### Webhook delivery

Enable `watch` and restrict `TG_WEBHOOK_ALLOWED_HOSTS`. The following `watch` arguments forward bursts of matching messages or reactions to a receiver you control.

```json
{
  "action": "create",
  "name": "client-reply",
  "account": "personal",
  "chat": -1001234567890,
  "direction": "incoming",
  "contains": "/urgent|invoice/",
  "settle_sec": 10,
  "one_shot": true,
  "ttl_sec": 86400,
  "webhook_url": "http://127.0.0.1:4123/webhooks/task-abc",
  "secret": "replace-with-a-shared-secret"
}
```

`watch(action="list",account="personal")` includes that account and matching wildcard rules. `test` and `delete` take `watch_id`. Test delivery uses a synthetic event. A one-shot watch disables after successful delivery. Verify the raw request body against `X-TG-MCP-Signature` and deduplicate by `replay_key`. The separate `watches.sqlite3` contains secrets. See [SECURITY.md](SECURITY.md) for access policy, storage, transport and audit details.

## Running as a Daemon

### systemd

For a system service, give the dedicated `tgmcp` user access to the project and create private writable `data` and `sessions` directories. Set `TELEGRAM_SESSION_DIR=/srv/tg-mcp/sessions` in the environment file. Save this unit as `/etc/systemd/system/tg-mcp.service`.

```ini
[Unit]
Description=tg-mcp Telegram MCP Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=tgmcp
UMask=0077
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
uv sync --locked
uv run ruff check tg_mcp tests
uv run ruff format --check tg_mcp tests
uv run ty check tg_mcp
uv run pytest
```

## License

MIT. See [LICENSE](LICENSE).
