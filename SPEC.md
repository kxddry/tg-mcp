# tdotme server contract

tdotme serves MCP over stdio and stateless Streamable HTTP. Both transports use the same Rust types for discovery, argument validation and dispatch. Diagnostics go to stderr.

[Discovery](#discovery) · [Identity](#account-and-message-identity) · [Live reads](#live-telegram-data) · [Events](#events-and-recovery) · [SQL](#local-analysis) · [Sync](#mirror-updates) · [Batch](#batch-reads) · [Media](#media) · [Writes](#authorized-changes)

## Discovery

The `read-only+draft` default enables nine read tools and `draft`. The latter can modify Telegram drafts. Sending and forwarding require separate permissions. See [tool grants](SECURITY.md#tool-grants).

Use `tools/list` for the enabled subset of 15 tools and their input schemas. Call the exact names returned, including `TG_TOOL_PREFIX`. Discovery and list responses carry private five-minute cache hints. Restart the server and reconnect clients after profile changes.

The examples below are MCP `tools/call` parameters with no prefix. Send `arguments` as an object. Unknown fields and type mismatches fail validation. Use JSON booleans, string enums such as `"my_chats"` and arrays for `ids` and `include`, even with one element.

| Resource | What it returns | Requires |
| --- | --- | --- |
| `telegram://health` | Account status, tools, permissions, event position, sync and rate state | Always available |
| `telegram://schema/brief` | Column names by table, identity, coverage and FTS joins | `sql` |
| `telegram://changelog` | Markdown release notes bundled with the binary | Always available |
| `telegram://schema` | SQLite tables, keys, coverage fields and FTS joins | `sql` |
| `telegram://inbox` | Up to 100 unread or manually marked, non-archived dialogs from the mirror | `sql` |

JSON resources return their content directly. Clients using the discovery lifecycle can subscribe to health and inbox updates when available. Read the resource again on notification.

### Output controls

Direct calls to `messages`, `search`, `chats`, `people`, `media` and `wait` support `select` and `format`. SQL already returns positional rows. Writes keep their receipts. Output options do not change permissions or the records saved to the mirror.

- **compact** is the default. Read `account` and `chat_id` from the row, its enclosing group or `meta.account`. A single-chat history carries its common `chat_id` once. The date is `date_utc`. Missing optional message fields mean no supplied value. Empty links, reactions, buttons and custom emoji lists are omitted, as are false pin flags. For attachments use `type`, `mime_type` and `file_size`. A code block may point into the returned `text` with zero-based `offset` and `length` in Unicode scalar values. Ambiguous blocks keep their own text.
- **rows** replaces a primary list with `columns` and positional `rows`. A multi-chat history packs each chat separately under `chats`. Missing cells are JSON null. When present, combine `day_utc` with the `time` column as UTC and look up `sender_id` in `senders`. Event fields shared across all rows may appear once in `common`. Single objects stay objects. With `select` the requested columns come first, without date or sender factoring.
- **full** keeps expanded records, including legacy names and per-message transcription hints. Use `health(format="full")` or `telegram://health` for cache and worker diagnostics. `health(check_updates=true)` also returns diagnostics and can contact GitHub.
- **select** takes 1 to 128 field paths of up to 256 bytes each. For example, `messages(chat=101, select=["id","sender","text","media.type"])`. Dotted paths become literal output keys. Selection reads the expanded record, preserves source and diagnostic fields when applicable, and leaves errors and continuation metadata on the envelope. Select identifiers needed for citations. Persistent downloads return a receipt and do not accept `select`.
- **view** is a shortcut in place of `select`. Use `ids` for message or chat coordinates and `brief` for 180-character previews. On `chats` this requests the last message unless explicitly disabled. For `messages` and `search` use `conversation` for text, authors and replies or `files` for file metadata and captions. Views change the displayed fields. Use `kind="files"` to filter history. A direct `messages` read skips transcript enrichment for `ids`, `files` and selections that do not request speech fields.
- **preview_chars** sets a 1 to 4,096 character limit on each message text and transcript in history, search and chat previews. Excerpts center on a literal case-insensitive query hit where possible. Check `text_truncated` and `transcript_truncated` before quoting. Retrieve the original by ID for exact context.

A compact chat uses `type` and `is_bot`. Omitted booleans such as `is_forum` and `is_pinned` default to false. Empty mention and reaction counts default to zero only on verified reads. Preserve `unread_unverified` and `coverage:null` as unknown.

### Results and partial success

Parse the first text block as JSON. Any following image blocks contain JPEGs in manifest order. Handle MCP errors separately, including an unknown tool name.

| Signal | Client action |
| --- | --- |
| `ok=false` | Read `error.code`, `error.message` and optional `error.detail`. Respect `error.retry_after_sec`. |
| `ok=true` | Read `data` and `meta`. Check `data.errors` and `meta.account_errors` before treating a result as complete. |
| `meta.truncated=true` | Check limits, `meta.stopped_reason` and any continuation. Some scans and size limits have no cursor. |
| `meta.next_cursor` | Repeat the original arguments with `cursor` set to this token. On `INVALID_CURSOR`, restart the query and deduplicate. |

For multi-chat `messages` and batched `media`, inspect `meta.summary` even on success. Its counts satisfy `requested = succeeded + failed + skipped`. Counts refer to requested targets on this call. One successfully checked empty chat counts as one success. Eight chats skipped by a rate limit count as zero successes.

| `status` | Meaning |
| --- | --- |
| `complete` | Every target succeeded and the requested page has no known continuation. |
| `truncated` | All targets succeeded, but at least one result was cut short. Inspect continuations. |
| `partial` | Some targets succeeded and some failed or were skipped. |
| `failed` | At least one target failed and none succeeded. |
| `skipped` | All targets were skipped. |

The summary describes the source read. Nested batch steps carry it in the step's data before selection and response size limits. Inspect individual errors and page boundaries separately. A full page of failed transcriptions can have `truncated=false` and `status="failed"`. Retry only eligible missing items under the [speech policy](#inspection-and-speech).

Dialog, search and merged history cursors live in memory for up to 15 minutes. A restart, eviction or changed source can invalidate a cursor earlier. Under a chat allowlist, a scan can reach its limit before finding another visible result.

The default call deadline is 55 seconds (`TELEGRAM_TOOL_TIMEOUT_SECONDS`), including all steps of a batch. Rate limits apply per account and operation, with extra limits for some peers. One tool call can make several Telegram requests. Check `health` for rate state. After a write timeout, [verify the result before retrying](#delivery-and-retries).

## Account and message identity

Read `data.accounts` and `data.default_account` from the `health` tool. Each account reports `label`, `ready` and an optional `error`. Use the label as `account`. For example, `TELEGRAM_SESSION_NAME_WORK=office` defines the label `work` and the session file `office.session`. Set `TG_DEFAULT_ACCOUNT` to pin the default. Otherwise the server prefers `personal`, then `default`, then the first label in sorted order.

| Entity | Stable key within a mirror |
| --- | --- |
| Account | Label bound to the Telegram user ID on connection |
| Chat | `account`, signed 64-bit `chat_id` |
| Message | `account`, `chat_id`, `id` in live message rows or `msg_id` in SQL and events |
| Queued message | `account`, `chat_id`, `scheduled_id` and the matching topic when present. Queue IDs have a separate namespace. |
| Forum topic | `account`, `chat_id`, `topic_id`. General is topic 1. |

Message, story and topic IDs in tool requests are positive signed 32-bit integers. An ordinary group reply thread does not count as a forum topic.

Peer arguments such as `chat` accept a signed dialog ID, a username, a Telegram link, a phone number starting with `+`, a local alias or `"me"`. A bare name can match an alias first. Use `@username` to bypass aliases. A message link resolves the peer. Supply the message ID separately.

### Across accounts

Use `account="all"` for dialog lists, a single `normal` chat history, `my_chats` search, `people` with `action="aliases"` or `draft` with `action="list"`. Merged history excludes comments, Saved Messages filters and multi-chat requests. Pass an explicit account for a write.

Merged results carry `account` on each row. The server applies the overall limit after merging. `data.accounts` lists successful sources. If some fail, inspect `meta.account_errors` and any `meta.account_retry_after_sec` by label. The combined `meta.retry_after_sec` is the longest reported delay. If every source fails, the call fails and reports the longest available delay in `error.retry_after_sec`.

## Live Telegram data

| Tool | Selection | Default / maximum limit |
| --- | --- | --- |
| `chats` | List dialogs or pass `chat` to inspect one. Use `include` for topics, participants, admins, drafts, saved sections or full details. | 30 / 200 |
| `messages` | Read history, `ids`, context around `around_id`, or filter by `query`, `from_user` or `topic_id`. | 30 / 200 for a single scan |
| `search` | Search `my_chats` by default. `public_chats` discovers peers without pagination. `public_posts` uses Telegram's search quota. | 20 / 100 |
| `people` | Resolve `query` or inspect profiles, contacts, aliases, common chats, photos, stories and your own story viewers. Alias lists also work offline. | 50 / 200, up to 1,000 for contacts |

For dialog lists, omit `archived` or pass `false` for the main folder. Pass `true` for the archive or explicit JSON `null` for both. With `public_posts`, use `check_only=true` to inspect `data.quota`. The server does not authorize paid search.

For `messages`, `kind` also supports `pinned`, `scheduled`, `photos`, `files`, `voice`, `links` and `calls`. Choose one of calls, `comments_of` or Saved Messages filters (`saved_peer`, `saved_tag`) per request. These modes take one account, ID or date bounds and a limit. Use `meta.next_before_id` as `before_id` when returned.

By default, `messages` saves returned history to the mirror except for scheduled messages. Set `sync_to_db=false` to skip that snapshot. The setting affects this request only. Live updates and periodic refresh run independently.

### Incremental history

Set `checkpoint=true` on a normal direct history scan for one account or a set of chat targets. The first newest-first read establishes the high-water mark. For later polls, merge `meta.checkpoint` into the next call, retaining the same options and any date floor. With multiple targets replace `chats`, remove the old `after_map` and inherited bounds, and keep the resolved account and topic on each entry. An empty poll retains the lower bound. If a target was missed, apply only `meta.checkpoint_updates` by account, chat and topic and retain all other saved positions. Handle `meta.resume` separately. A checkpoint tracks new arrivals. Continue older history with the ordinary page bounds.

Checkpoints exclude merged accounts, upper bounds, newest-first overrides, ID lookups, unread, sender and text filters, and special histories. The caller saves positions. The server does not mark the conversation read.

- `after_id` and `before_id` are exclusive. A lower bound alone defaults to ascending order. Set `reverse=true` for oldest first or `false` for newest first.
- `from_date` and `to_date` are inclusive. Supply `YYYY-MM-DD` or ISO 8601 timestamps. A date covers the whole day and a missing time zone means UTC. Telegram timestamps have whole-second precision. A valid interval containing no whole second returns an empty page. Reversed dates fail with `INVALID_DATE`.
- For a single-account scan, pass `meta.next_after_id` as `after_id` or `meta.next_before_id` as `before_id` when present. Keep the account, chat, topic, filters and order unchanged. Even an empty page can have a continuation if the scan budget ran out while filtering. Under a chat allowlist, continuation requires another visible match.
- For a [merged history scan](#merged-history), pass `meta.next_cursor` as `cursor`. ID lists and `around_id` have no continuation.
- With `unread_only`, a manually marked dialog can fall back to recent history when the unread scan finds no matches. A partial scan keeps its continuation and order.
- `ids` takes up to the first 200 IDs in a single chat. Repeated IDs within that input window return once, in first occurrence order. Use `around_id` separately. `context_size` defaults to 5 on each side and caps at 50, allowing up to 101 messages per chat.

For independent offsets, send `messages` with `chats` instead of `chat`. The server processes the first 20 entries. Ordinary scans and ID lists cap at 30 per chat. The `around_id` context limit still applies separately.

1. Supply a peer or an object with exactly one of `chat`, `chat_id` or `id`. For example, `{"chat":101,"account":"work","after_id":42,"topic_id":null}`.
2. Omitted `account`, `topic_id` and `after_id` inherit the outer values. Explicit `null` clears an inherited topic or offset. Each account must be a single label. The outer request also rejects `account="all"`.
3. Use `after_map` to fill missing lower bounds, for example `{"work:101":42,"202":0}`. Use account-qualified numeric IDs for stable identity. Among the supplied chat name and resolved numeric ID, a scoped key wins over a plain key and the numeric ID wins within a scope. A bare local alias and an explicit `@username` have independent offsets, even when spelled alike. A lookup by the peer's public username is a fallback when no direct key matches. With no `chats`, the map keys select the chats and each key supplies its own offset.
4. Save progress separately for each account, chat and topic. Check `data.chats`, `data.errors`, `meta.truncated`, `meta.skipped_timeout` and `meta.skipped_rate_limited`. Each error identifies the account, requested chat and effective `topic_id` when set. Keep the prior offset for failed or skipped chats.
5. In a multi-chat read, look for `next_after_id` or `next_before_id` on each `data.chats` entry. Use a separate `chat` request for each distinct upper bound because `before_id` applies to the whole batch.

In a multi-chat result, `data.chats[].index` and `data.errors[].index` start at zero relative to this request. Map-only requests follow sorted keys. If a limit, time budget or the 20-chat cap stops processing, `meta.stopped_reason` names `rate_limited`, `timeout_budget` or `max_chats`. Wait for `meta.retry_after_sec` when present, then call `messages` with `meta.resume.args`. This continues with the skipped targets only. Handle failed entries and truncated individual histories separately.

When the argument serialization exceeds 8192 bytes, `meta.resume.args_omitted="size"` replaces the arguments. Use the zero-based `meta.resume.from_index` to take the remaining suffix of `chats` (retain the full offset map) or of the sorted keys for a map-only request. Preserve the resolved account and filters.

### Merged history

Call `messages` directly with `account="all"` and one `chat`. For example, start with `{"account":"all","chat":101,"topic_id":7,"after_id":40,"limit":10}`. Repeat **all** original arguments, including the original bounds and limit, adding or replacing only `cursor` with `meta.next_cursor`. A short or empty page can have a cursor while the server scans a sparse topic. Stop when the cursor is absent and check errors from every page.

- The cursor supports `kind="normal"` (the default), including date, topic, query and sender filters. Merged `ids`, `around_id` and `unread_only=true` reads remain available without pagination. A cursor on another mode or a changed request fails with `INVALID_CURSOR`. An active source resolving to a different user, chat or sender also invalidates the cursor.
- Each label resolves the chat independently. Keep both copies of a message visible through two accounts, even when the IDs and dates match. Deduplicate only by `(account, chat_id, id)`. A single new `before_id` or `after_id` can skip another account's rows.
- A paged scan selects the returned rows before saving message snapshots and looking up transcripts. These rows share one automatic recognition budget in output order. Reusing the same valid cursor reads the page again, so newly cached text can replace transcription hints. On `STALE_SNAPSHOT`, retry the same input.
- For stable histories with dates increasing or equal in ID order, the merged order is `date_utc`, then `id`, both in the requested direction, then account label ascending. The server advances each source past emitted rows or an empty filtered scan. If it detects incompatible date and ID order, it returns `INVALID_RESPONSE`. Read the accounts separately in that case. These are live reads. Bound the period and reconcile changes separately.
- `data.accounts` includes the successful sources for this call. Exhausted sources drop out. A temporary failure keeps the source's previous position. Respect `meta.retry_after_sec` and continue with the returned cursor. If all active sources fail temporarily, retry the same input. A recovered source can return earlier rows, so sort the combined results again after partial failures. Permanent failures appear in `meta.account_errors` and leave the scan. Read those accounts separately once available.

## Events and recovery

`wait` reads a shared in-memory buffer of 2,000 events. By default it waits up to 30 seconds for future `new` events across accounts (`after_seq=-1`) and returns up to 50 events, with a maximum of 200. Other `kinds` are `edit`, `delete` and `reaction`. A numeric chat ID can span accounts. Resolving a chat name selects the specified or default account.

1. Capture `data.boot_id` and `data.last_seq` from `health` before setup or an initial history read.
2. Pass those values to `wait` as `boot_id` and `after_seq`. After each response, save the returned pair even if `data.events` is empty.
3. If `data.gap` or `data.reset` is true, reconcile with bounded history reads. The buffer cannot reconstruct every missed edit, deletion or reaction.

New messages and edits in `wait` and `watch` include a `service` boolean for Telegram service notifications. Sync checkpoints the Telegram update position after a whole batch. A failed batch can replay events after reconnect. Deduplicate new messages by account, chat and message ID.

## Local analysis

Request `chats(include=["coverage"])` for a single chat or a dialog list. Each card's `coverage` reports `history_complete`, `oldest_synced_date_utc`, `synced_messages_count` and `last_backfill_at` for its account. A newer live top invalidates a prior completion flag. Null coverage means unknown, including list entries restricted to individual topics. Inspecting whole-chat coverage directly needs whole-chat access. These fields describe the retained mirror. Verify recent activity and gaps with live reads before claiming that a time interval contains no matches.

Use `sql` to query the local SQLite mirror, including when Telegram is offline. Start with `telegram://schema/brief` and read `telegram://schema` for full SQL definitions. SQL spans every retained account. Bind an account filter when you need one identity. A nonempty chat allowlist disables SQL and its resources.

| Before reporting a total | Check |
| --- | --- |
| Dialog membership | `chats.in_dialogs` covers the main folder and archive. Partial scans preserve unseen membership. |
| History coverage | `history_complete`, `oldest_synced_date_utc` and `synced_messages_count`. The count includes retained service messages and excludes deleted rows. |
| Forum unread counts | Look for `sync_state.key` equal to `topics:<account>:<chat_id>` with value `1` updated within ten minutes. |
| Deletions | Filter `messages.is_deleted=0` explicitly. A tombstone can retain text. |

SQLite triggers maintain `messages_fts` and `transcripts_fts` in the same transaction as their source tables. Join each index by `rowid` only to its own table. Join transcripts to messages on `account`, `chat_id` and `msg_id`. Story transcripts use negative IDs. Double-quote FTS5 terms containing `-`, `@`, `:`, `/` or `+` inside the bound search expression.

This search returns up to ten matching messages across retained accounts, newest first.

```json
{
  "name": "sql",
  "arguments": {
    "sql": "SELECT m.account,m.chat_id,m.msg_id,m.text FROM messages m JOIN messages_fts f ON m.rowid=f.rowid WHERE messages_fts MATCH ? AND m.is_deleted=0 ORDER BY m.date_utc DESC LIMIT 10",
    "params": ["folder"]
  }
}
```

Send one read-only `SELECT` or `WITH` statement, up to 65,536 bytes. Bind `params` as an array for positional parameters or an object for named parameters. Values may be strings, numbers, booleans or `null`. Integers must fit in a signed 64-bit value. Results contain `columns` and positional `rows`. Blobs use base64.

The default budgets are 200 rows (`TG_SQL_MAX_ROWS`), 65,536 result bytes (`TG_SQL_MAX_BYTES`) and 500,000 SQLite steps (`TG_SQL_STEP_LIMIT`). Set `max_rows` per query up to the configured cap. Row and byte limits can set `meta.truncated`. A step limit interrupts the query with `SQL_STEP_LIMIT`.

## Mirror updates

A live server runs one update listener per available account. A closed stream or temporary connection failure triggers a reconnect after `TELEGRAM_CONNECTION_CHECK_INTERVAL` (default 60 seconds), subject to flood waits. Authorization and identity errors require operator action. A live `doctor` check connects without starting sync, speech or webhook workers.

Periodic refresh runs per connected account. It prunes old rows, refreshes drafts and scans dialogs, topics, history and pins. History writes check for intervening edits. The worker sleeps between passes.

| Setting | Default | Scope |
| --- | --- | --- |
| `TG_MIRROR_REFRESH_SEC` | 300 | Seconds between passes, minimum effective delay 30 |
| `TG_MIRROR_DIALOG_LIMIT` | 1,000 | Dialog scan budget per folder |
| `TG_MIRROR_BOOT_CHATS` | 40 | Ordinary chats for history per pass. Zero skips dialog scans after draft refresh. |
| `TG_MIRROR_BOOT_MSGS` | 30 | History page size, capped at 100. Zero skips history and pin refresh. |
| `TG_MIRROR_RETENTION_DAYS` | 90 | Age cutoff for dated messages, their transcripts and old orphan transcripts |

A recorded deletion marks the message deleted and removes the corresponding transcript. Pruning clears history completeness for affected chats. Disconnected accounts keep their rows. To stop periodic refresh and pruning, clear `TG_MIRROR_AUTO_STT` and set `TG_MIRROR_SYNC_ENABLED=false`. Live updates and reads can still write to the mirror.

## Batch reads

`batch` runs one to eight steps in order under one deadline. Give each step a unique `id` of 1 to 64 ASCII letters, digits or underscores. `item` and `index` are reserved. Supply a literal `tool` and an `args` object. Each tool must be enabled.

Set `format` on the batch. The default `compact` removes redundant fields from steps without an explicit `select`. Use `full` to skip compaction. Put `select`, `where`, `emit` and `dedup` on the step. Direct-call presentation options such as `view` and `format="rows"` are unavailable inside `args`.

| Eligible tool | Batch arguments |
| --- | --- |
| `chats`, `messages`, `people`, `search`, `sql` | Usual arguments |
| `health` | No arguments |
| `draft` | `list` only, with optional `account` and `chat` |
| `media` | `info`, `sheet` or `transcribe` with target, date and pagination fields. Transcription can upload audio. |

Omit `action` for the default `list` or `info`. An explicit `null` action fails. Nested batches, waits, mutations and persistent file transfers are excluded.

This example reads the latest mirrored messages for up to five local aliases, even while Telegram is offline. It binds both the account and chat so identical chat IDs stay separate.

```json
{
  "name": "batch",
  "arguments": {
    "steps": [
      {
        "id": "peers",
        "tool": "people",
        "args": {"action":"aliases","account":"all","limit":5},
        "select": ["account","user_id","alias"]
      },
      {
        "id": "recent",
        "tool": "sql",
        "for_each": "$peers.aliases",
        "args": {
          "sql": "SELECT msg_id,text FROM messages WHERE account=? AND chat_id=? AND is_deleted=0 ORDER BY msg_id DESC LIMIT 3",
          "params": ["$item.account","$item.user_id"]
        }
      }
    ]
  }
}
```

### References and iteration

Only values inside `args` expand as templates. References read a prior step's filtered, projected data before compaction, deduplication and byte limits. Set `emit=false` to hide a step's result and images while keeping its data available to later steps. The server still executes the step and validates each resolved request before dispatch.

For a search step named `hits`, use `for_each="$hits.results"` to read each `$item.chat_id` and `$item.id`. Put `select` on the step. Direct-only output options such as `view` and `format` inside its `args` fail preflight before any step runs.

| Form | Meaning |
| --- | --- |
| `$peers.aliases[0].user_id` | An exact reference preserves the JSON type. Indexes start at zero. `[-1]` selects the last item. |
| `"from {$item.alias}"` or `"from ${item.alias}"` | Interpolate a scalar into a string. Null becomes empty text. Arrays and objects fail. |
| `"for_each":"$peers.aliases"` | Run once per selected element. `$item` holds the element and `$index` its zero-based position after source filtering. |
| `$item[0]` | Read the first column when iterating over SQL rows. |

A missing field in `args` resolves to `null`. An unknown step raises `BATCH_REF_ERROR`. A price such as `$100` stays literal unless step `100` exists. A `for_each` source must be an exact reference to an array or an explicit null, which produces no iterations. A missing source fails. Each resolved invocation has a 4 MiB substitution budget.

### Filtering and projection

`where` filters a list of objects. Without a loop it filters the output. With `for_each`, the server checks each filter key against the source rows. If every key or its first path component occurs somewhere in those rows, the entire filter applies to the source before the step `limit` (default 15, clamped to 1 through 15). Otherwise it applies to each call's output.

All conditions must match. For example, adding `"where":{"account":"work"}` to the `recent` step above runs SQL only for work aliases already returned by `peers`.

| Condition | Match |
| --- | --- |
| `{"out":false}` | Exact equality |
| `{"id":{"gte":10,"lt":20}}` | A range. Other comparisons are `gt`, `lte` and `ne`. |
| `{"account":{"in":["work","default"]}}` | Membership in a list |
| `{"reply_to_id":{"exists":true}}` | A non-null value |
| `{"text":{"contains":"folder"}}` | Case-insensitive substring for strings, exact element for arrays |

If every `select` field exists on the result object, the selection applies there. Otherwise it applies to each object in the primary list, such as `messages` or `aliases`. Selecting `sender.id` produces the literal key `"sender.id"`, still addressable as `$item.sender.id`. Selecting `reply_to` keeps `reply_to_peer_id` when present. Nonempty `errors` survive projection.

For multi-chat history, output `where` filters chats. A step with `"select":["id","text"]` projects each nested message and keeps chat identity, count and page boundaries. Use `"select":["chat_id"]` to omit the message lists.

Filter and project positional SQL rows in SQL. A step can select the result's `columns` or `rows`. Filtering out tiles from an image sheet fails because the image would still contain those tiles. Bind untrusted values with SQL `params`. Interpolation into the SQL string changes the statement itself.

### Overlapping history windows

Use `dedup=true` on a `for_each` step calling `messages` with `chat`, `around_id` and one account per iteration. Keep the message list in the projection. This reduces repeated output. Each iteration still reads its window.

The step returns groups by account, chat and topic. Scheduled messages stay separate. Each group has unique `messages` in ascending ID order and `hits` with the original iteration `index`, `around_id` and ordered `ids` of matching rows. The output restores message IDs even if `select` omitted them. Conflicting versions of a projected message form separate groups.

### Reading batch results

- `data.results` maps visible step IDs to data. A regular loop returns an array of successful results. `meta.steps_completed` includes hidden steps. `meta.returned` counts step IDs left in the response. Check `data.errors`, each result's `errors` and `account_errors`, and any source `summary` even after filtering.
- Visible single calls carry `next_cursor`, `next_before_id` or `next_after_id` on the step result when available. Multi-chat history keeps ID bounds on each chat. For loops and hidden steps, look in `data.progress[]` by `step_id` and zero-based loop `index`. Hidden summaries, target errors and incomplete chat bounds also appear there.
- Optional `progress` entries can also carry `stopped_reason`, `retry_after_sec`, `retry_page` or `truncated` without a cursor. For skipped chat targets, apply `resume.from_index` to the original input. After a transcription timeout, `next_index` identifies the first unattempted target. A loop limit can set `meta.truncated` without a progress entry.
- `continue_on_error` defaults to `true` for loops and `false` otherwise. A continued failure records `step_id`, `code`, `message` and, in loops, `index`. Failed iterations leave no placeholder. A failed ordinary step that continues yields `null`. Invalid references and forbidden actions can still fail the batch.
- Check `meta.stopped_reason` for `timeout_budget` or `rate_limited` and respect `meta.retry_after_sec`. An early failure can return a tool error instead of partial data.
- `max_bytes` defaults to 96,000 and clamps to 4,096 through 200,000 for JSON. The server trims earlier steps first. Check `meta.trimmed_for_max_bytes` and `meta.trimmed_steps` for shortened text, missing rows or dropped results. Re-read a `trimmed` page from its original bounds. A truncated hit lists only surviving IDs.
- If diagnostics alone exceed the budget, check `meta.omitted_progress`, `meta.omitted_errors` and `meta.omitted_diagnostics`. At most two JPEGs follow the JSON. Trimming a step that supplied an image suppresses all JPEGs and sets `meta.images_truncated`.

## Media

For one target, pass `chat` and exactly one of `msg_id`, `story_id` or a zero-based `profile_photo_index`. For lists, use `msg_ids`, `story_ids` or `targets`. Each target object selects one item and can supply its own `account` and `chat`. Only message targets accept `topic_id`.

| `action` | Result | Explicit target limit |
| --- | --- | --- |
| `info` (default) | Metadata | 30 |
| `view` | JPEG preview of an image | 1 |
| `sheet` | JPEG grid and tile details | 16 |
| `inspect` | Document preview, image, audio transcript or video analysis | 1 |
| `transcribe` | Speech from audio or video | 10 |
| `download` | Persistent transfer to an approved directory | 1 |

The default compact reply omits duplicate image metadata, sheet labels and redundant target fields. Transcriptions keep IDs, speech, model and cache status. Use `format="full"` for original attachment details, `source_id` and the video `frame_manifest`. For lists, match `data.items` and `data.errors` by zero-based `index` and `account`. Check `meta.summary`. Compact replies omit `data.rate_limited_remaining` when zero.

A sheet maps each successful item to a one-based `tile`. Start at a profile photo index or scan chat photos with `from_date` or `to_date`. Use `chat="feed"` without a selector for story feed metadata or a sheet. If `meta.retry_page` is true, retry the same page after the delay and deduplicate earlier successes.

### Document excerpts

Use `action="inspect"` with one message or story. Text, Markdown, HTML, PDF, DOCX and XLSX support these controls. ZIP inspection lists entries only.

- `pages` selects up to 512 one-based PDF page numbers. Results follow document order and skip duplicates. Without a selection, inspection covers at most the first 512 pages.
- `query` searches extracted text for a case-insensitive literal of 1 to 256 characters. `data.matches` returns up to 10 excerpts with `text` and, for PDFs, `page`. Nearby hits can share an excerpt. Search scans up to 2 MiB of text.
- `excerpt_chars` limits each match to 1 through 24,576 characters (default 320) and must fit the query. Without `query`, it limits the entire `data.text` preview. The combined text budget is 24 KiB. Check `meta.truncated` before treating an empty search as conclusive.

### Inspection and speech

Preview input limits include 20 MiB for a single image and 25 MiB for documents and video. Media marked as temporary cannot be downloaded persistently or sent for transcription through `media`.

Video inspection uses `ffmpeg` and `ffprobe`. Use `at_sec` alone for one frame or `start_sec` and `end_sec` for a window. Set `frames` to 2 through 16 for uniform samples. Compact replies give actual sample times in `time_sec` or `frame_times_sec` in grid order. Check for a fallback thumbnail, `transcribe_error` or `transcribe_skipped`.

**Any visual control skips audio uploads.** Use `include_segments=true` with visual controls for cached segments overlapping the window. With only `frames`, the window spans the recording. Compact replies omit these segments by default. Full replies include them when available.

For one message or story without visual controls, `transcribe` and `inspect` accept `timestamps=true` for both text and timed segments. Use `segments_only=true` to request timings and omit the transcript. `segments_complete` indicates whether segment text reproduces the transcript after whitespace normalization. If false, read the cached text without timing options. Missing timings can require another paid upload.

| Trigger | Provider and conditions |
| --- | --- |
| History read | `TELEGRAM_INCLUDE_TRANSCRIPTS` defaults to true. With `messages` and `media` enabled, `TELEGRAM_TRANSCRIBE_ON_READ=true` can request Telegram Premium recognition for eligible voice notes. |
| Explicit transcription or full inspection | `TELEGRAM_TRANSCRIBE_PROVIDER` selects `local`, `external` or `off`. If omitted, a nonempty `TELEGRAM_TRANSCRIBE_OPENAI_API_KEY` selects external, otherwise off. Local recognition requires the `local-asr` build and an explicitly selected model. Engines with timings retain segments. Qwen3-ASR returns `TIMESTAMPS_UNAVAILABLE` for uncached timed requests. External timing uses `TELEGRAM_TRANSCRIBE_TIMED_MODEL` or a compatible ordinary model. |
| New incoming voice or round video note | `TG_MIRROR_AUTO_STT` requires sync and `media`. Use selectors such as `work:123` or `work:-1001234567890:42`. `TG_MIRROR_AUTO_STT_PROVIDER` defaults to `external`. Local and external rules must match the selected media provider. Only `telegram` accepts `work:*`. |

Read `health.data.speech` for the effective media provider, local model, history, Telegram on-read and background settings. `local_asr` indicates whether this binary includes local inference. Choosing a model is separate from build support. Use `health(format="full")` for `data.syncer.auto_stt` background counts. No key, endpoint or selectors are exposed.

On a cache hit, history includes `transcript`. Add `include:["transcript_source"]` to label it `local`, `external` or `telegram`. This field never requests a new recognition. Setting `TELEGRAM_INCLUDE_TRANSCRIPTS=false`, using `view="ids"` or `view="files"`, or selecting only fields unrelated to speech skips this enrichment.

Direct `messages` calls group eligible uncached voice and video notes in `data.batch_transcribe`. This optional array contains suggested calls with the prefixed `tool`, `args` (action, account, chat, up to 10 distinct `msg_ids` and optional `topic_id`), `provider` and `uploads_audio`. Each group preserves message order within its account, chat and topic. Use the calls for the notes you need, subject to the client's upload policy. Read `data.items[].transcript` and `data.errors` by `msg_id`. History itself never triggers an external upload.

Direct compact history omits individual `transcribe` hints. Use `format="full"` to keep them. Nested `batch` steps only include row hints because projection can discard messages. Transcription requires `media` and ordinary chat access. It works without transfer roots or persistent download permission.

The transcript cache checks account, chat, message or story and document identity. `TELEGRAM_TRANSCRIBE_PRIORITY=telegram` prefers cached Telegram text. The default `external` prefers the primary local or external result. Concurrent ordinary voice requests wait for the first download and reuse its saved text. If the mirror detects a deletion or a superseded recording, refresh the target after `STALE_RECORDING`.

On a direct group transcription with an external provider, `meta.stopped_reason="timeout_budget"` signals a partial result. Keep completed items. If present, `meta.next_index` starts the unprocessed tail. Check the cache separately for any `TRANSCRIBE_UNCONFIRMED` item. Its upload may already have incurred a charge.

Immediately before a cloud upload, the server records a two-minute retry guard in the mirror. Pending and failed attempts block ordinary repeats for that recording (`TRANSCRIBE_RETRY_LATER`). History shows `transcript_skipped="retry_later"` and the remaining `retry_in_sec` in place of a new hint. A successful cache write clears the guard. Restarting with the same mirror preserves it. A crash before dispatch can leave a guard even if the provider received no bytes. `force=true` bypasses the cache and guard. Forced retries, retries after expiry and retries with another mirror can incur another fee. See [voice setup](docs/voice.md) and [network access](SECURITY.md#network-access).

## Authorized changes

| Tool | Operations and constraints |
| --- | --- |
| `draft` | `list`, `save` or `clear` a cloud draft. `send` with `clear_draft=true` also requires this grant. |
| `send` | Send text, one `file_path` or an album of 2 to 10 `file_paths`. Reply quotes use UTF-16 offsets. Message reactions take `msg_id` and a `reaction` string or array. [Story actions](#story-replies-and-attachments) use separate IDs. |
| `forward` | Supply `chat`, `to_chat` and either `msg_id` or up to 100 distinct `msg_ids`. `hide_caption=true` requires `hide_author=true`. |
| `message_action` | Edit, delete, forward, pin, unpin, click buttons or vote. For `vote_poll`, use the poll's string tokens in `options`. An empty array retracts a vote when allowed. |
| `triage` | Manage read receipts, unread marks, notifications, dialog pins, archives, membership, blocking, topics, folders and local aliases. |
| `watch` | `list`, `create`, `test` or `delete` rules in a separate SQLite store. A test sends a real HTTP request. |

### Draft verification

After `draft(action="save")`, `saved=true` records Telegram's acknowledgement. A bounded live read checks the rendered text and reply target in the same account, chat and topic. `verification` is `matched`, `missing`, `changed`, `ambiguous` or `unavailable`. The comparison uses the text visible to MCP and ignores formatting entities. A client can edit a draft at any time. Inspect the addressed draft with `action="list"` before making any further changes. A failed verification never replays the save.

### Story replies and attachments

Use `people(action="stories", query="me")` for your own stories or pass the owner's username. The active list is the default. Keep the account, `peer_id` and `id` together. Story IDs can repeat across owners. Pass the owner as `chat` and the ID as `story_id` to `media` to inspect the content.

| Intent | Tool and arguments |
| --- | --- |
| Reply to an active user story | `send` with `account`, owner as `chat`, `reply_story_id` and text or one `file_path`. Photos use JPEG or PNG. Video uses MP4 or MOV. Voice replies use an Ogg/Opus file and `voice_note=true`. |
| Set or remove a story reaction | Use the same `send` target with one `reaction` (emoji or `custom:ID`) or `remove_reaction=true`. Omit text, files, `msg_id` and `big`. |
| Publish a personal story | `send` with explicit `account`, `chat="me"`, one vertical photo or video up to 30 MiB, and `story_audience` set to `close_friends`, `contacts` or `everyone`. Optional `text` is the caption. |
| List your story's viewers | `people(action="story_viewers", account="work", story_id=42)`. Omit `query` or use `me`. Replace the label and ID with the actual owner account and its story ID. |

Replies and reactions require both `people` and `send`. The server verifies the owner and expiry before sending and rechecks the story after uploading a reply. Unavailable stories stop the operation. Replies are immediate and support one attachment. For verification, inspect `reply_story_id` and `reply_story_peer_id` in live history, or `sent_reaction` in the story list. The server uses ffprobe for voice and video validation.

Publication requires the `send` grant and a profile without a chat allowlist. Specify the audience only when authorized to publish. Omitting `story_audience` keeps the ordinary Saved Messages behavior for `chat="me"`. An explicit null or an unsupported audience is invalid. The server checks availability before staging and posts for 24 hours without pinning. On success check `published`, `story_id` and `delivery_state="published"`. With `audience_verified=false`, Telegram assigned an ID without confirming the audience. Recheck your active stories before reporting visibility. After an uncertain response, verify the existing story before any new attempt.

Viewer results identify the `owner_id` and `story_id`. Each `viewers[]` row describes a view with an optional reaction, a public forward with a message ID, or a public repost with a `repost_story_id`. Keep each row's `peer_id`. A forward identifies its public destination. Check `meta.partial` for known gaps, then continue with the same account and story using `cursor=meta.next_cursor` while available. A chat allowlist requires access to the owner, filters the results and suppresses overall counts. Telegram can limit availability of older viewer lists. When available, `has_viewers` on your own story indicates whether Telegram still exposes the list.

File paths resolve on the host running tdotme. Stage files in an approved directory on that host before calling `send`. Keep them available until a pending upload finishes. Check delivery before removing temporary copies.

### Delivery and retries

1. When `send` returns `sent=false` with `status="uploading"`, repeat the same arguments plus `upload_id` on the same server within five minutes. Staging and delivery have separate audit records.
2. Inspect `delivery_state` for text and file sends. `scheduled` means queued, `sent` means Telegram accepted immediate delivery, and `unknown` requires reconciliation. None implies the recipient has read the message. The legacy `sent=true` also applies to queue acknowledgements. Inspect `warning` and `draft_cleared` separately.
3. On `SEND_UNCONFIRMED`, a timeout or a lost response, check Telegram before resubmitting. The MTProto client disables automatic replay after ambiguous I/O errors. A failed response can follow a successful remote change.

### Scheduled messages

1. Read `messages(kind="scheduled")` for the intended account, chat and topic. The receipt and each queued row expose `scheduled_id`. Album receipts also carry `scheduled_ids`. Existing `id` or `message_id` fields in this context identify queue entries only. Never pass them to an ordinary edit or delete.
2. To act on one verified entry, call `message_action` with `action="send_scheduled_now"` or `action="cancel_scheduled"`, explicit `account`, `chat`, `scheduled_id` and the matching `topic_id` if present. Sending now also needs the `send` grant. The operation targets the existing entry in Telegram's queue.
3. Check `delivery_state`. A confirmed publication returns `sent` and its live `message_id`, even when publication won a race with cancellation. Confirmed removal returns `cancelled`. A missing entry (`SCHEDULED_MESSAGE_UNAVAILABLE`), unmatched response or dispatch timeout leaves the outcome unknown. Check `error.detail`, the queue and live history. The `from_scheduled` flag identifies a published scheduled message. Identical text or identical numeric IDs alone cannot prove the mapping. Never create a copy to resolve an uncertain state.

### Webhook delivery

By default, a rule matches new incoming messages across accounts, waits eight seconds for related events and disables itself after one successful delivery. Specify `account`, `chat`, `topic_id` or `sender` to narrow matches. `contains` accepts a case-insensitive substring or a regular expression between slashes. Set `ttl_sec` to expire the rule or `one_shot=false` for repeated delivery.

The worker groups events in memory. It can retry transport failures, HTTP 429 and server errors up to twice. Deduplicate deliveries with `X-TG-MCP-Replay-Key`. The last event determines the key. Edits, deletions and reactions include the server boot ID and sequence number. Reconcile important changes independently because pending deliveries can be lost on restart.

See [Security and privacy](SECURITY.md) for tool grants, storage, auditing and webhook verification.
