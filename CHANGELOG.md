# tdotme 0.5.1

## Search and read context in one call

Reconnect your MCP client to pick up the revised tool definitions. `batch` now shows how to follow a search with `for_each="$hits.results"`. Step-level `select` controls the fields. Placing direct-only output options inside step arguments stops the batch before any step runs. The PDF page schema now starts at 1.

This patch includes the [compact reads in 0.5.0](https://github.com/kxddry/tdotme/releases/tag/tdotme-v0.5.0). Try `messages(chat=101, format="rows")` for long conversations and `checkpoint=true` for repeated reads. The [token benchmark](https://github.com/kxddry/tdotme/blob/tdotme-v0.5.1/benchmarks/README.md) checks the returned data alongside token counts.

# tdotme 0.5.0

## Smaller Telegram reads

Reconnect MCP clients to refresh the 15 tool definitions. **Read responses are compact by default.** Look for `chat_id` on the enclosing conversation and `date_utc` on the message. Use `format="full"` for expanded records. Read `health(format="full")` for worker and video cache diagnostics.

- Use `messages(chat=101, format="rows")` for long conversations. The same 30 synthetic messages took 3,519 tokens in 0.4.0, 1,789 with the new default and 870 in rows, including the request. [Reproduce the measurements](https://github.com/kxddry/tdotme/blob/tdotme-v0.5.0/benchmarks/README.md).
- Select fields on direct reads. Preview recent activity with `chats(unread_only=true, view="brief")`, search around literal matches and use `checkpoint=true` to track new history by account, chat and topic.
- In `batch`, hide intermediate data with `emit=false` or join overlapping `around_id` windows using `dedup=true`. Hidden steps still execute. Check `data.progress`, errors and continuations. Budget trimming prioritizes the last step.
- Search attachments with `media(action="inspect", query=...)` or select PDF pages. Focused video inspection skips cached speech unless requested. Timed transcription supports `segments_only=true` and reports whether the segments cover the full text.
- Reuse `data.batch_transcribe` for missing voice and video note text. A timed-out group can return completed transcripts. Check `TRANSCRIBE_UNCONFIRMED` separately from the unstarted tail. Recheck the cache before retrying a potentially billed upload.

[Output formats and migration](https://github.com/kxddry/tdotme/blob/tdotme-v0.5.0/SPEC.md#output-controls) · [Agent examples](https://github.com/kxddry/tdotme/blob/tdotme-v0.5.0/docs/agents.md)

# tdotme 0.4.0

## Telegram stories

Use the existing `people`, `media` and `send` tools. Reconnect clients to pick up the new arguments.

- Reply to an active user story with text, a photo, video or Ogg/Opus voice note. Use `reply_story_id` and the owner's chat. A file reply checks the story again after upload.
- Use the same target to set or remove a reaction. Check `sent_reaction` in the story list when reconciling an uncertain response.
- Publish one vertical photo or video to your own account for 24 hours. Use `chat="me"`, an explicit account and `story_audience` set to `close_friends`, `contacts` or `everyone`. Check `published`, `story_id` and `audience_verified`.
- Use `people(action="story_viewers")` on your own stories. The response distinguishes viewers, public forwards and reposts. Check `meta.next_cursor` and `meta.partial` before reporting totals.

The default profile still disables sending. An unrestricted profile with the `send` grant and upload access can now publish personal stories. Chat allowlists block publication. See [permissions](https://github.com/kxddry/tdotme/blob/tdotme-v0.4.0/SECURITY.md#tool-grants) and the [story contract](https://github.com/kxddry/tdotme/blob/tdotme-v0.4.0/SPEC.md#story-replies-and-attachments).

# tdotme 0.3.0

## Scheduled messages

- Check `delivery_state` on text and file sends. A `scheduled` receipt confirms a queue entry. The legacy `sent` flag remains true when Telegram accepts it.
- Read `messages(kind="scheduled")`, then use `message_action` with `send_scheduled_now` or `cancel_scheduled` and the original account, chat, topic and `scheduled_id`. Sending now also requires the `send` grant. A missing entry or ambiguous response needs reconciliation. The server never sends a replacement copy.

## Reliable reads

- Continue history scans through sparse topics, date bounds and equal message IDs on different accounts. Follow the [history cursors](https://github.com/kxddry/tdotme/blob/tdotme-v0.3.0/SPEC.md#incremental-history) even on empty pages.
- Multi-chat reads and media batches report per-target outcomes in `meta.summary`. Multi-chat reads provide `meta.resume` for skipped targets. Request `coverage` in `chats` to see how much history the local mirror holds.
- Direct history reads group missing voice and video note transcripts into suggested calls. Check the provider and upload policy before invoking them.

## Drafts, stories and files

- Draft saves report a separate read-back result. An unverified save never triggers a second write.
- Reply to an active user story with `send`, an explicit account and `reply_story_id`. Both `send` and `people` must be enabled.
- Attachment paths are resolved on the MCP server host. Path errors now explain where to stage local files.

The default tool grants are unchanged. Reconnect MCP clients after upgrading to refresh their tool schemas. See the [delivery contract](https://github.com/kxddry/tdotme/blob/tdotme-v0.3.0/SPEC.md#delivery-and-retries).

# tdotme 0.2.1

## Voice notes and transcripts

- Concurrent requests for the same voice note share the audio download and reuse the saved transcript. If tdotme observes a deletion or replacement during transcription, it rejects the stale result with `STALE_RECORDING`. Refresh the message or story before retrying.
- The two-minute guard against duplicate cloud uploads now survives server restarts with the same mirror. After `TRANSCRIBE_RETRY_LATER`, wait for the remaining interval and check the cache. A crash just before sending can leave the guard in place even if no audio reached the provider. Using `force=true` or retrying after expiry can incur another fee.

## Delivery timeouts

When a send times out after dispatch, including a resumed video album, `SEND_UNCONFIRMED` now includes `error.detail.delivery="unknown"`. Check Telegram before resending. A timeout during preparation still returns `TIMEOUT`.

See the [retry rules](https://github.com/kxddry/tdotme/blob/tdotme-v0.2.1/SPEC.md#inspection-and-speech) and [upgrade instructions](https://github.com/kxddry/tdotme/blob/tdotme-v0.2.1/docs/operations.md#update-or-uninstall). Existing profiles and mirror schemas need no changes.

# tdotme 0.2.0

## Voice notes

- For a voice note without text, `messages` now suggests a ready-to-use `media` call and identifies whether it will upload audio. OpenAI-compatible transcription works without Telegram Premium, a GUI or a download directory.
- Existing speech keys, endpoints, model selections and Telegram Premium settings carry over. History reads never send audio to an external speech provider. Explicit transcription, full inspection and configured background rules can incur charges.
- Concurrent requests share cached results. A short retry guard helps avoid repeat charges after an uncertain upload.
- `TELEGRAM_DOWNLOAD_SUBDIR=.` now means the first allowed directory. A request can still add a nested subdirectory.

## Setup and upgrades

Run `tdotme setup` to configure individual groups or skip them and keep your settings. The standard build includes cloud transcription. Local inference requires a separate build and explicit model installation. On macOS and Linux, use `bash install.sh --local-asr` with this release's installer, then choose a model under **Voice transcription**. The download is verified before activation. See [model choices and privacy](https://github.com/kxddry/tdotme/blob/tdotme-v0.2.0/docs/voice.md) and [upgrade instructions](https://github.com/kxddry/tdotme/blob/tdotme-v0.2.0/docs/operations.md#update-or-uninstall).

The local build includes adaptations from [Hex](https://github.com/anomalyco/hex/tree/v3.9.1) under the [MIT license](https://github.com/kxddry/tdotme/blob/tdotme-v0.2.0/src/models/HEX-LICENSE). Model weights are downloaded separately.

# tdotme 0.1.1

New profiles use `read-only+draft`. An agent can read messages and save a reply in Telegram for you to review. It can also replace or clear an existing draft. Sending, forwarding and other account actions stay disabled.

The installer preserves existing profiles. An explicit `TELEGRAM_EXPOSED_TOOLS=read-only` still disables draft changes. If you omitted the setting or left it blank, the new default applies. Set it explicitly before upgrading if you need strictly read-only tools.

## Install

**macOS and Linux** (arm64 and x86_64, glibc on Linux)

```sh
curl -fsSL https://github.com/kxddry/tdotme/releases/latest/download/install.sh | bash
```

**Windows** (x64 PowerShell)

```powershell
& ([scriptblock]::Create((Invoke-RestMethod https://raw.githubusercontent.com/kxddry/tdotme/main/install.ps1)))
```

The installer checks the binary against `SHA256SUMS` and opens setup on the first interactive install. Have your Telegram [API ID and hash](https://my.telegram.org/apps) ready. Access includes all cloud chats by default. To choose a smaller scope before login, [skip setup and configure the profile](https://github.com/kxddry/tdotme/blob/main/docs/setup.md#choose-what-the-client-can-read).

# tdotme 0.1.0

tdotme brings Telegram to AI agents through the Model Context Protocol. The server, account login, local index, HTTP proxy and diagnostics ship in one Rust executable.

## For agents

- Combine up to eight read steps in one `batch` call. Feed selected fields into later steps, filter rows and bound the response in bytes.
- Search messages and transcripts on disk with SQLite FTS5. Use live Telegram reads to check context or fill gaps in a partially synced mirror.
- Resume events with a boot ID and sequence number. The `service` flag distinguishes events such as pins from conversational messages.
- Inspect documents, image sheets and video frames. History and attachment reads agree on video type and duration even when Telegram also supplies audio metadata.

## For operators

- Version 0.1.0 introduced nine read tools and separate grants for drafts, sending, other changes, webhooks and persistent file transfers.
- Restrict access to chats or forum topics. Restrictions remove SQL and the schema and inbox resources.
- Connect one client over stdio or let multiple trusted clients share one authenticated HTTP process.
- Check files with `tdotme doctor --offline`. Run `tdotme doctor` with the server stopped to check live connectivity. The server validates update positions before use and releases session locks on shutdown.

See the [tdotme website](https://ivakudry.me/tdotme) for installation and [security guidance](https://github.com/kxddry/tdotme/blob/main/SECURITY.md) for access controls.
