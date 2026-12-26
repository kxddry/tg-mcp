# Gramgrep: Telegram MCP tool guide

Gramgrep is a self-hosted Telegram MCP server for AI agents. Use these tools to search and read chats and forum topics, inspect attachments and voice transcripts, query the local SQLite FTS5 mirror, and opt in to actions. Settings live in `~/.config/gramgrep/.env` (Windows: `%USERPROFILE%\.config\gramgrep\.env`); see [the configuration template](../.env.example).

[Install](../README.md#install) · [Live reads](#live-reads) · [Media](#inspect-media) · [Mirror queries](#mirror-and-batching) · [Actions](#optional-actions) · [Updates](updating.md)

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
| `wait` | Long-poll live events (`kinds` defaults to `["new"]`; also supports `edit`, `delete`, `reaction`). |
| `batch` | Run up to eight declarative read steps with projections, filters and references. |
| `health` | Inspect runtime state and version. Pass `check_updates=true` to check GitHub for a newer stable tag. |
| `draft` | Opt in to `list`, `save` or `clear` drafts, including forum topics. |
| `send` | Opt in to text, files, albums, replies, quotes, scheduled sends and reactions. |
| `message_action` | Opt in to button clicks, votes, edits, deletion, forwarding and message pins. |
| `triage` | Opt in to read acknowledgements, unread marks, notifications, archive, dialog pins, joining/leaving groups and channels, blocking/unblocking users and bots, folders, topics and local aliases. |
| `watch` | Opt in to managing and dispatching persistent event webhooks (`kinds` defaults to `["new"]`). |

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

File previews cover PDF, text and code including Markdown sent as `application/octet-stream`, cleaned HTML, DOCX paragraphs and tables, XLSX sheet names and cells, and a ZIP directory listing without extraction. Text previews are limited to 24 KiB. See [the resource limits](../SPEC.md#media-and-transcripts).

### Find a moment in a video

Start with `media(action="inspect",chat=123456789,msg_id=31)` for a video, round video note or animation. The first block includes the duration and a `frame_manifest`. The second block is a JPEG. Read the grid left to right, then top to bottom. Each entry has a numbered tile, pixel bounds, a short printed timecode and the more precise `time_sec` to pass to the next call.

| What to inspect | Add to the same call |
| --- | --- |
| One frame from the manifest | `at_sec=4.233333` returns the frame on screen then, without labels, up to 2560 px on its longest edge. |
| A few seconds around an event | `start_sec=3,end_sec=6` finds scenes in that half-open interval. Omit either boundary to use the start or end of the video. |
| A fixed sequence of samples | `start_sec=3,end_sec=6,frames=12` keeps repeated views of the same scene. `frames` accepts 2 through 16 and also works on its own. |

Use seconds from the beginning of the file. The end of a window is exclusive. Choose a window that contains at least one frame timestamp. `at_sec` stands alone and must be less than the video duration. A held frame can start before the requested instant. The result gives both `requested_at_sec` and the actual `time_sec`. All three controls work for a single message or story.

The default `adaptive` grid favors scene changes and removes near duplicates while keeping the two ends. A static clip can yield only two tiles. `uniform` requests can return fewer than the requested count when the source has fewer distinct presentation times. Long or expensive clips use bounded seeks. A `sparse` overview can miss a brief flash. Narrow the window for a closer look. Missing codecs or oversized files can yield a thumbnail and a reason on a full overview. A focused request reports an error if the requested frames cannot be returned.

**Any explicit video control skips external speech recognition**, even with `force=true`. If timed speech is already available, the response can include overlapping `segments`. Identical inspections reuse the derived JPEG for up to five minutes after checking the live message or story again. `video_cached` describes the JPEG. `cached` describes speech.

### Optional speech recognition

| Setting | Default | Effect |
| --- | --- | --- |
| `TELEGRAM_INCLUDE_TRANSCRIPTS` | `true` | Include one available text per message. Set `false` to skip both the cache and Telegram recognition in `messages`. Explicit `media` calls still work. |
| `TELEGRAM_TRANSCRIBE_ON_READ` | `false` | Ask [Telegram](https://core.telegram.org/api/transcribe) for missing voice text on Premium accounts. Requires both `messages` and `media`. |
| `TELEGRAM_TRANSCRIBE_PRIORITY` | `external` | When both versions exist, choose `external` or `telegram` for ordinary reads and untimed media calls. |

Any single matching cache entry wins regardless of priority. Priority never starts a second transcription. A `messages` read never uploads audio to the external provider. When enabled, Telegram recognition uses the account session and handles up to five uncached voice messages per call across all chats and accounts. It waits up to five seconds in total. Scheduled messages and disappearing recordings are excluded.

Read `transcript` on each message. Add `include=["transcript_source"]` to see which version was selected. For `transcript_pending=true` or `transcript_skipped="limit"`, request that message again with `messages(chat=123456789,ids=[32])`. A `transcript_error` leaves the message available. Final text is cached unless you pass `sync_to_db=false`. Check `health().data.transcribe` for effective settings and `is_premium` for each connected account.

Use `media(action="transcribe",chat=123456789,msg_id=32,force=true)` to request fresh external speech even with a Telegram cache hit. The response includes that fresh version. A later plain read follows your configured priority. Timed reads always use the provider version.

Set `TELEGRAM_TRANSCRIBE_OPENAI_API_KEY`, `TELEGRAM_TRANSCRIBE_OPENAI_URL` and `TELEGRAM_TRANSCRIBE_OPENAI_MODEL` for an OpenAI-compatible endpoint. A full `inspect` on speech media can send audio too. Videos send a locally extracted mono track. Silent videos still produce grids.

Use `media(action="transcribe",chat=123456789,msg_id=32,timestamps=true)` for one recording or add `timestamps=true` to a full video inspection. A successful response includes the transcript and a `segments` array. Each entry has `start` and `end` in seconds and `text`. For example, take the midpoint of a segment and use it as `at_sec` to see what was on screen during that phrase.

- To keep the ordinary model and use a separate model only for timed calls, set `TELEGRAM_TRANSCRIBE_TIMED_MODEL=gpt-4o-transcribe-diarize` for [OpenAI diarized JSON](https://developers.openai.com/api/docs/guides/speech-to-text). For providers that support `verbose_json` with segment timestamps, specify a compatible model such as `whisper-1`. When the ordinary model is one of these two names, leaving the setting blank reuses it. Check `health().data.transcribe.timestamp_model`.
- A cached transcript with no timings can trigger one new upload on an explicit timed request. `force=true` bypasses cached results. Invalid or missing timings leave previous speech intact. `transcribe` reports `TIMESTAMPS_UNAVAILABLE` when the selected model cannot supply segments. An otherwise successful video inspection reports speech failures separately in `transcribe_error`. The server never guesses when a phrase was spoken.
- Timed requests work on one full message or story. For a sequence of questions, request timed speech once and then use visual controls for detail.

Background speech recognition is off by default. `TG_MIRROR_AUTO_STT=personal:123456789,work:-1001234567890:42` enables it for new incoming voice messages and round video notes in the specified chats or topics. It needs sync, `media`, STT credentials and chat access. It does not process historical messages.

## Mirror and batching

`telegram://health` returns diagnostics and cached update status. `telegram://changelog` contains the installed release notes. Both resources are available under any tool policy. When `sql` is enabled and no chat allowlist applies, `telegram://schema` describes the tables, FTS columns, membership and coverage. `telegram://inbox` lists up to 100 unread or manually marked non-archived dialogs. Query the mirror for cross-account questions and use live tools for current state.

`search` queries Telegram live. Use `sql` for local FTS5 joins over the mirror: sync starts with recent messages and grows coverage in the background, so check coverage before reporting totals. A chat allowlist disables `sql`.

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
| Send a voice recording | `send(chat=123456789,file_path="/srv/out/recording.ogg",voice_note=true)` for one OGG/Opus file. |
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
| Join a channel, supergroup or invite link | `triage(action="join",chat="@channel")` or `triage(action="join",chat="https://t.me/+AbCdEf")` |
| Leave a group, supergroup or channel | `triage(action="leave",chat=-1001234567890)` |
| Block or unblock a user or bot | `triage(action="block",chat=123456789)` or `action="unblock"` |
| Manage folders | `triage(action="create_folder",chat=123456789,title="Review")` then `folder_add` or `folder_remove` with `chat` and `folder_id`. `rename_folder` and `delete_folder` use `folder_id` without `chat`. |
| Manage topics | `triage(action="create_topic",chat=-1001234567890,title="Review")`. Use `rename_topic`, `close_topic` or `pin_topic` with `topic_id`. |
| Name a chat locally | `triage(action="set_alias",chat=123456789,alias="team")` then `chats(chat="team")`. Remove with `clear_alias`. |

Albums contain 2-10 files. Quote offsets are UTF-16 code units and default to the first match. `clear_draft=true` also requires `draft`. A plain reply-keyboard button also requires `send`. `callback_data` and `callback_hex` select current inline callbacks. `options=[]` retracts a vote where Telegram allows it. Deletion in a channel or supergroup affects everyone. Private deletion defaults to local removal.

Use `enabled=false` to undo a toggle, including reopening a topic. `mute` accepts an optional timezone-aware ISO `until` and can target a topic. `mark_read` defaults to history through the latest verified message. `max_id` limits history only. On partial failure check `error.detail.completed` and `pending`.

### Webhook delivery

Enable `watch` and restrict `TG_WEBHOOK_ALLOWED_HOSTS`. The following `watch` arguments forward bursts of matching events (`kinds` defaults to `["new"]`; also supports `edit`, `delete`, `reaction`) to a receiver you control.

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

`watch(action="list",account="personal")` includes that account and matching wildcard rules. `test` and `delete` take `watch_id`. Test delivery uses a synthetic event. A one-shot watch disables after successful delivery. Verify the raw request body against `X-GRAMGREP-Signature` and deduplicate by `replay_key`. The separate `watches.sqlite3` contains secrets. See [SECURITY.md](../SECURITY.md) for access policy, storage, transport and audit details.
