# [![tg-mcp · Telegram for agents. Install tg-mcp](docs/assets/tg-mcp.svg)](#install)

tg-mcp lets Claude Code, Claude Desktop, Cursor, Codex, T3 Code, and other MCP clients search chats and read attachments across your Telegram accounts. **Read-only by default.**

[**Install**](#install) · [Benchmark](#agent-benchmark) · [Examples](#try-it) · [Tools](docs/guide.md) · [Privacy](#permissions)

## Agent benchmark

We fetched the last 10 messages from each of 8 chats. With `batch` and `select`, tg-mcp returned all 80 IDs and message bodies in one MCP call using **60–74% fewer tokens** than the other three servers.

![Request and response tokens for 80 messages. tg-mcp batch used 1,602 tokens in one MCP call. chigwell/telegram-mcp used 4,006, dryeab/mcp-telegram 5,585 and fast-mcp-telegram 6,179, each in eight calls.](docs/assets/benchmark.svg)

We verified every result against the same synthetic inbox. Token counts include requests and response text (`o200k_base`). The server still reads each chat separately.

[**Full results**](benchmarks/README.md) · [Run it yourself](benchmarks/README.md#reproduce) · [Sample inbox](benchmarks/inbox.txt)

<details>
<summary>How field selection affects token usage</summary>

The full `messages` response took 8,585 tokens, including senders, dates, and links. Asking for just `id` and `text` took 1,602. These are the first two steps of the batch.

```json
{
  "steps": [
    {
      "id": "810000001",
      "tool": "messages",
      "args": {"chat": 810000001, "limit": 10},
      "select": ["id", "text"]
    },
    {
      "id": "810000002",
      "tool": "messages",
      "args": {"chat": 810000002, "limit": 10},
      "select": ["id", "text"]
    }
  ]
}
```

For a single message in one chat, chigwell used 66 tokens and tg-mcp used 114 with `batch`.

</details>

## Install

**Windows** (PowerShell 5.1 or 7, [Git for Windows](https://gitforwindows.org/))

```powershell
irm https://raw.githubusercontent.com/kxddry/tg-mcp/main/install.ps1 | iex
```

**macOS and Linux** (Git and curl)

```bash
curl -fsSL https://raw.githubusercontent.com/kxddry/tg-mcp/main/install.sh | bash
```

The [PowerShell](install.ps1) and [Bash](install.sh) installers set up [uv](https://docs.astral.sh/uv/) if needed and install the latest stable release.

1. Get your API ID and hash from [my.telegram.org](https://my.telegram.org/apps). Sign in by phone or QR. Leave HTTP off for a single client.
2. Use the printed configuration for Claude Code, Claude Desktop, Cursor, Codex, or T3 Code. Your client can read all your cloud chats unless you [limit access](#permissions) first.

> Who’s waiting for a reply on Telegram? Skip muted chats and quote each unanswered question.

<details>
<summary>Install without signing in</summary>

```powershell
$installer = irm https://raw.githubusercontent.com/kxddry/tg-mcp/main/install.ps1
& ([scriptblock]::Create($installer)) -NoSetup
```

```bash
curl -fsSL https://raw.githubusercontent.com/kxddry/tg-mcp/main/install.sh | bash -s -- --no-setup
```

Run the installer again without the flag to sign in. It keeps your installed version and credentials. After setup, run these commands from `~/.config/tg-mcp` to print the configuration again.

```text
tg-mcp doctor --offline
tg-mcp config --mode stdio
```

</details>

<details>
<summary>Multiple accounts, shared servers, and Docker</summary>

- To add an account, run `tg-mcp auth --account work` in `~/.config/tg-mcp` and reconnect.
- For multiple clients, share [one authenticated HTTP server](docs/deployment.md#streamable-http). Each Telegram session needs a single owner.
- [Docker](docs/deployment.md#docker) · [systemd](docs/deployment.md#systemd)

</details>

## Try it

### Check a requirement before writing a migration

> If I delete a folder, what happens to the files? Check the team chat, my DMs with Maya, and her spec.

![The team chat asks whether deleting a folder deletes its files. Maya says to keep them in All Files. Her attachment storage.md specifies ON DELETE SET NULL.](docs/assets/decision.svg)

**Keep the files.** Maya’s spec calls for `ON DELETE SET NULL`. Test that the files still appear in All Files after you delete the folder.

<details>
<summary>Three MCP calls</summary>

Searching for “folder” finds Maya’s question. Her answer doesn’t contain that word, so the agent reads the next two messages and opens the attachment.

```json
[
  {"name": "search", "arguments": {"query": "folder"}},
  {"name": "messages", "arguments": {"chat": 101, "around_id": 42, "context_size": 2}},
  {"name": "media", "arguments": {"action": "inspect", "chat": 101, "msg_id": 44}}
]
```

[Run this example offline](#development) with [fictional chats](tests/test_docs_contract.py).

</details>

### More prompts

| Task | Ask your agent |
| --- | --- |
| [Client call](docs/guide.md#live-reads) | Check the group chat and my DMs. What do I still owe the client? |
| [Gift ideas](docs/guide.md#mirror-and-batching) | What’s Dad been talking about buying? Check if he’s bought it yet. |
| [Repair bill](docs/guide.md#inspect-media) | Which parts did the mechanic mention in voice notes but leave off the estimate? |
| [Bug report](docs/guide.md#find-a-moment-in-a-video) | Find the tester’s screen recording and show me the frame before the app froze. |
| [Year in review](docs/guide.md#mirror-and-batching) | Which chats grew the most this year? Flag gaps in the history. |

With Telegram Premium, set `TELEGRAM_TRANSCRIBE_ON_READ=true` in `.env` for [voice transcripts](docs/guide.md#optional-speech-recognition) without an external API key.

Install `ffmpeg` and `ffprobe` to extract video frames and audio.

## Permissions

Set `TELEGRAM_ALLOWED_CHAT_IDS` in `~/.config/tg-mcp/.env` to restrict access to [specific chats or forum topics](SECURITY.md#tool-and-account-access). Your MCP client and its model can see the results.

By default, the agent can’t send or delete messages or mark chats as read. To let it save drafts, add this line and reconnect.

```dotenv
TELEGRAM_EXPOSED_TOOLS=read-only+draft
```

> Draft a reply to Maya in my usual style. I’ll send it myself.

<details>
<summary>Where does my data go?</summary>

tg-mcp reads Telegram over MTProto and indexes messages locally in SQLite with FTS5. Default retention is 90 days. Check [sync coverage](docs/guide.md#mirror-and-batching) before relying on totals.

- Keep the config directory private. It contains credentials, sessions, and message data.
- A chat allowlist disables SQL. Narrowing it later leaves previously stored data on disk.
- If you configure a speech provider, tg-mcp can send it audio during transcription and full media inspection.
- Sending, editing, chat management, and webhooks require [separate permissions](docs/guide.md#optional-actions). `all` includes deletion.

[Security model](SECURITY.md) · [Configuration reference](.env.example)

</details>

## Updates

Check with `tg-mcp update` or `health(check_updates=true)`. [Back up your data](docs/updating.md#before-installing), then run `tg-mcp update --apply`.

- **Standalone HTTP** from 1.6.1 onward shuts down cleanly and asks `Launch the server now? [Y/n]` after a successful upgrade. Use `--restart` to skip the prompt. If you're upgrading from 1.6.0 or earlier, stop and start the server yourself this time.
- **Stdio** clients own the server process. Disconnect before updating and reconnect afterwards.

Using the Windows preview? Run the [PowerShell installer](#install) once more to switch to stable.

[Upgrade guide](docs/updating.md) · [From 1.2 or earlier](docs/updating.md#from-12-or-earlier) · [Changelog](CHANGELOG.md)

## Development

Run the folder example without a Telegram login.

```bash
git clone https://github.com/kxddry/tg-mcp.git
cd tg-mcp
uv sync --locked
uv run pytest -q -s -k readme_folder_demo
```

<details>
<summary>Run all checks</summary>

```bash
uv run ruff check tg_mcp tests
uv run ruff format --check tg_mcp tests
uv run ty check tg_mcp
uv run pytest
```

</details>

[Architecture](SPEC.md) · [CI](https://github.com/kxddry/tg-mcp/actions/workflows/ci.yml) · [Releases](https://github.com/kxddry/tg-mcp/releases) · [MIT license](LICENSE)
