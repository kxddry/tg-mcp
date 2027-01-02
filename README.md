# [![tdotme · Telegram MCP for AI agents](docs/assets/social.png)](#quickstart)

<!-- mcp-name: io.github.kxddry/tdotme -->

**tdotme is a fast, lightweight Telegram MCP server for AI agents, written in Rust.**

Search personal Telegram accounts, read the replies around a decision and inspect the attached spec from your editor. One executable includes the MTProto client and a local SQLite index. **Agents can prepare drafts by default. You send them.**

[Website](https://ivakudry.me/tdotme) · [Quickstart](#quickstart) · [Agent recipes](docs/agents.md) · [Benchmarks](benchmarks/README.md) · [Tool reference](SPEC.md) · [Security](SECURITY.md)

| 0.80 ms | 28.3 MiB | 8 steps |
| :--- | :--- | :--- |
| Median local search for 20 ID pairs across 100,000 messages | Stripped macOS arm64 executable (0.1.0) | Maximum per `batch` call, with references between steps |

[Benchmark details](benchmarks/README.md) · Warm SQLite FTS5 reads over MCP stdio on Apple silicon. A separate idle server with an empty offline mirror used 15 MiB of resident memory. Live Telegram requests depend on the network.

## Quickstart

Get an API ID and hash at [my.telegram.org/apps](https://my.telegram.org/apps). Run one command in a private terminal. The installer downloads the native binary, checks its SHA-256 digest and opens setup on the first interactive install.

**macOS or Linux** · Apple silicon, Intel and 64-bit ARM or x86 Linux with glibc

```sh
curl -fsSL https://github.com/kxddry/tdotme/releases/latest/download/install.sh | bash
```

**Windows** · x64 PowerShell

```powershell
& ([scriptblock]::Create((Invoke-RestMethod https://raw.githubusercontent.com/kxddry/tdotme/main/install.ps1)))
```

[Review Bash](install.sh) · [Review PowerShell](install.ps1) · [Download binaries](https://github.com/kxddry/tdotme/releases/latest) · [Build from source](docs/setup.md#install-from-a-checkout)

Enter your credentials in the terminal, scan the QR code in **Telegram → Settings → Devices → Link Desktop Device**, then choose your MCP client. Use `tdotme setup --phone` for phone login.

> [!IMPORTANT]
> The default `read-only+draft` profile lets clients read **all cloud chats** on connected accounts and save, replace or clear Telegram drafts. Sending is disabled. To restrict chats or turn off draft changes, [configure access before login](docs/setup.md#choose-what-the-client-can-read).

| Client | Connect |
| --- | --- |
| Claude Desktop | `tdotme config --client claude-desktop` |
| Codex | `tdotme setup --connect codex` registers the server |
| Cursor, VS Code, OpenCode, T3 Code | `tdotme config --client cursor` · replace `cursor` with `vscode`, `opencode` or `t3` |
| Other stdio clients | `tdotme config --client json` |

The `config` commands print settings to merge into your client. [Setup and troubleshooting](docs/setup.md)

Reconnect the client and try this prompt.

> Check Telegram health. In Saved Messages, find the last three files I sent myself. Give me the filenames and dates. Leave everything unchanged.

## From a search hit to a decision

> Before I implement folder deletion, check Telegram. Should deleting a folder also delete its files?

In this example, a search for **folder** finds the question. The answer never uses the word.

| What the agent reads | Evidence |
| --- | --- |
| Search hit · #42 | “If I delete a folder, do the files go too?” |
| Reply to #42 · #44 | “Keep them. They should show up in All Files.” |
| Implementation | Keep each file and clear its folder reference. |

With `batch`, the agent can search and fetch the surrounding messages in **one MCP call**. The server passes IDs between steps. Only the selected fields come back to the model.

<details>
<summary>See the single MCP call</summary>

These are the parameters for `tools/call` on the default account. The first step keeps only message coordinates. The second reads context for each hit.

```json
{
  "name": "batch",
  "arguments": {
    "steps": [
      {
        "id": "hits",
        "tool": "search",
        "emit": false,
        "args": {"query": "folder", "limit": 2},
        "select": ["chat_id", "id"]
      },
      {
        "id": "context",
        "tool": "messages",
        "for_each": "$hits.results",
        "dedup": true,
        "args": {"chat": "$item.chat_id", "around_id": "$item.id", "context_size": 2},
        "select": ["chat_id", "id", "reply_to", "date_utc", "text"]
      }
    ]
  }
}
```

Read `data.results.context` by chat. Each group's `hits` lists the IDs in each window. Check `data.errors`, `data.progress` and `meta.truncated`. One MCP call can make several Telegram requests. For replies farther down the thread, use the [tested local query](docs/agents.md#find-a-question-and-its-direct-replies).

</details>

## Keep the context small

- **Read a conversation.** Responses are compact by default. On the [same 30 synthetic messages](benchmarks/README.md), request and response together cost 3,519 tokens in 0.4.0, 1,789 with the new default and 870 with `format="rows"`. For fewer fields try `messages(chat=101, select=["id","text"])`.
- **Find the relevant passages.** Try `search(query="folder", view="brief")`. Retrieve the full message by ID before quoting it. To see the latest unread conversations, use `chats(unread_only=true, view="brief")`.
- **Limit tool discovery.** Set `TELEGRAM_EXPOSED_TOOLS=search,messages,batch` to advertise just those tools and `health`.
- **Choose live or local data.** Use `search` for live Telegram results. Use `sql` for joins, counts and full-text search across cached messages and voice transcripts. Check coverage before counting. The mirror retains 90 days by default and can be incomplete.
- **Read only what changed.** Resume `wait` with a cursor or use `messages(checkpoint=true)` with up to 20 chat targets to obtain new positions. Track each message by account, chat and message ID.
- **Transcribe voice notes.** Use `media` with `action="transcribe"` and your OpenAI-compatible provider without Premium or file export. [Local models](docs/voice.md) require a separate opt-in build.
- **Inspect attachments selectively.** Search documents with `query`, select PDF pages, view a contact sheet or request one frame from a video. Video decoding and audio extraction use optional FFmpeg tools.

## Choose the tools your agent gets

Check `meta.summary` on multi-chat and media reads. If Telegram rate-limits a group of reads, `messages` offers the remaining targets in `meta.resume.args`. Use `chats(include=["coverage"])` to check the local mirror before counting.

Draft saves include a read-back check. When sending is enabled, `delivery_state` distinguishes queued messages from immediate sends. To send a queued message now or cancel it, use its [scheduled ID](SPEC.md#scheduled-messages).

For [stories](SPEC.md#story-replies-and-attachments), use `people` to list stories or your own viewers, `media` to inspect the content and `send` to reply or react. To publish a personal story, specify the account, `chat="me"`, a vertical photo or video and the approved audience.

| Task | Tools |
| --- | --- |
| Check access and find conversations | `health`, `chats`, `people`, `search` |
| Read messages, media and incoming events | `messages`, `media`, `wait` |
| Query the local mirror and combine reads | `sql`, `batch` |
| Prepare replies for review | `draft` |
| Opt in to sending and other changes | `send`, `forward`, `message_action`, `triage` |
| Opt in to webhook delivery | `watch` |

New profiles enable the nine read tools and `draft`. Set `TELEGRAM_EXPOSED_TOOLS=read-only` in the [profile](.env.example) to disable draft changes. A chat allowlist disables SQL. Restart the server and reconnect clients after changing permissions.

## Run it your way

Use **stdio** for one client. For several clients, run **one HTTP server** and connect local clients through the built-in stdio proxy. Both modes use the same Rust binary and support multiple Telegram accounts. Each client shares the server's permissions. [Operations and Docker](docs/operations.md)

Want to try it without a Telegram login? From a checkout, run a two-account example with synthetic messages.

```sh
cargo test --locked --test offline mirror_batch -- --nocapture
```

[Contributing](CONTRIBUTING.md) · [Documentation index for agents](llms.txt) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)

tdotme is an independent project. It is not affiliated with Telegram.
