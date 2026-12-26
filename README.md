# Gramgrep: Telegram MCP Server for AI Agents

**grep your Telegram.** Gramgrep is a self-hosted Telegram MCP server for the AI agents you already use: Claude Code, Cursor, Codex, OpenCode, T3 Code and any other MCP client. Ask what was said in any chat, pull the surrounding thread, search a local index across accounts, and optionally read voice-note transcripts, video frames and documents. **Read-only by default.**

[![Gramgrep — grep your Telegram. Telegram MCP server for AI agents · Install](docs/assets/gramgrep.svg)](#install)

[Website](https://ivakudry.me/gramgrep) · [**Install**](#install) · [Why Gramgrep?](#why-gramgrep) · [Benchmark](#agent-benchmark) · [Examples](#try-it) · [Tools](docs/guide.md) · [Privacy](#permissions) · [FAQ](#faq) · [Updates](#updates) · [Uninstall](#uninstall)

## Install

Run **one command** in any folder. The first run installs Gramgrep and starts Telegram sign-in. Run the same command again to resume setup, show settings or [uninstall](#uninstall).

**Before you start:** use your personal Telegram account (not a bot). Go to [my.telegram.org/apps](https://my.telegram.org/apps) › **API development tools**, create an app (any title and short name) and copy its `api_id` and `api_hash`. Have your 2FA cloud password ready if one is set.

**Windows** (PowerShell 5.1 or 7)

```powershell
& { irm https://raw.githubusercontent.com/kxddry/gramgrep/main/install.ps1 | iex }
```

**macOS and Linux**

```bash
curl -fsSL https://raw.githubusercontent.com/kxddry/gramgrep/main/install.sh | bash
```

The [PowerShell](install.ps1) and [Bash](install.sh) scripts handle [uv](https://docs.astral.sh/uv/), Python and the verified release archive automatically. Git is optional, and your shell profile stays unchanged. The `gramgrep` command is installed to `~/.local/bin` (`%USERPROFILE%\.local\bin` on Windows); if it is not on your PATH, run it from that folder or add the folder to PATH. Prefer a local source checkout? See [Local checkout](docs/deployment.md#local-checkout).

1. **Sign in.** Enter the API ID and hash, then use your phone number or scan the terminal QR code in Telegram under **Settings › Devices › Link Desktop Device**. Using several clients? Answer **y** to *Share one HTTP server across several clients?* during sign-in; otherwise keep the default No.
2. **Choose a client.** Type the number (or name) shown next to your app, or choose **More clients via add-mcp**. Pressing Enter accepts `all`, which only prints settings and registers nothing. Keep stdio for one client; use [shared HTTP](docs/deployment.md#streamable-http) for several.
3. **Connect.** Check the target and confirm to add `telegram`. Your client can read all cloud chats unless you [limit access](#permissions) first. Reconnect it.
4. **Verify.** Ask your agent: *Call the `telegram` health tool and show `accounts` and `security.exposed_tools`.* Then try:

> Who’s waiting for a reply on Telegram? Skip muted chats and quote each unanswered question.

<details>
<summary>Automatic setup for 28 clients and T3 Code</summary>

[add-mcp](https://github.com/neon-solutions/add-mcp#supported-agents) supplies the client list, config paths and formats, including Codex, Cursor, Claude Code, Claude Desktop, VS Code and OpenCode. Setup checks the existing file before adding a single user-level entry. It uses Node.js and npm if available, otherwise uv supplies a temporary runtime. Choose **Print all built-in examples** to skip registration.

**T3 Code** uses its own MCP tools. Open T3 Code on the same machine and enable the `t3` command. Choose **T3 Code** and approve **Full access** in the browser to let setup manage the environment's servers. Setup requests revocation of this grant after the change. Start a new agent session. See [T3 Code permissions](https://github.com/pingdotgg/t3code/blob/main/docs/user/outside-agents.md#approve-access-and-permissions).

Run `gramgrep setup --list-clients` to see IDs, `gramgrep setup --connect codex` to register one or `gramgrep setup --disconnect codex` to remove its unchanged entry. T3 Code needs interactive approval. If another server uses the name `telegram`, review the existing entry before retrying.

With shared HTTP, start the server using the printed command. Each registered client launches `gramgrep proxy`, which reads the token from your private environment file and connects to the loopback server. Only the server opens your Telegram session.

</details>

<details>
<summary>Preview, skip sign-in or select a client</summary>

| What you want | Bash | PowerShell |
| --- | --- | --- |
| Preview without changing files | `--dry-run` | `-DryRun` |
| Install without signing in | `--no-setup` | `-NoSetup` |
| Show only T3 Code settings | `--client t3-code` | `-Client t3-code` |
| See all options | `--help` | `-Help` |

Use `codex`, `cursor`, `t3-code`, `claude-code`, `claude-desktop` or `all`. To install now and sign in later, run one of these commands.

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/kxddry/gramgrep/main/install.ps1))) -NoSetup
```

```bash
curl -fsSL https://raw.githubusercontent.com/kxddry/gramgrep/main/install.sh | bash -s -- --no-setup
```

Repeat the original [install command](#install) and press Enter to continue setup. If gramgrep is on your PATH, `gramgrep setup` also works. To turn off colors, set `NO_COLOR=1`.

**Already installed?** Rerunning the installer keeps your existing version and credentials. Follow [Updates](#updates) or run `gramgrep update --apply` to move to 2.0.0.

</details>

<details>
<summary>Manual client configuration</summary>

`gramgrep config --mode stdio --client cursor --env-file ~/.config/gramgrep/.env` prints a copy-paste entry for `claude-code`, `claude-desktop`, `cursor`, `codex`, `t3-code` or `all`. Its default mode is HTTP, so pass `--mode stdio` when the client starts the server itself. Use the absolute launcher path (`~/.local/bin/gramgrep`, or `%USERPROFILE%\.local\bin\gramgrep.exe` on Windows) because GUI clients may not inherit your shell PATH.

</details>

<details>
<summary>Multiple accounts, shared servers, and Docker</summary>

- To add an account, run `gramgrep auth --account work --env-file ~/.config/gramgrep/.env` and reconnect.
- For multiple clients, share [one authenticated HTTP server](docs/deployment.md#streamable-http). Each Telegram session needs a single owner.
- [Docker](docs/deployment.md#docker) · [systemd](docs/deployment.md#systemd)

</details>

## Why Gramgrep?

- **One-command setup for your client.** Install Gramgrep, sign in to Telegram and register the `telegram` MCP server in Claude Code, Claude Desktop, Cursor, Codex, OpenCode, T3 Code or one of 28 add-mcp clients. Works on macOS, Linux and Windows.
- **Finds the message, not just the chat.** Search live across chats with `search`, or query the local SQLite FTS5 mirror with `sql` for cross-account joins as it syncs in the background. Read forum topics, Saved Messages, channel comments, polls, reactions, optional voice transcripts and attachments.
- **Read-only by default.** Only read tools are exposed until you opt in to drafts, sending, chat management or webhooks. Restrict the agent further with chat and topic allowlists.
- **Token-efficient agent tools.** One `batch` call can run up to eight read steps with field selection. Our benchmark uses 60–74% fewer tokens than three other servers on the same 80-message inbox.
- **Self-hosted, multi-account, local-first.** Keep sessions, message data and transcripts on your machine. Add several Telegram accounts, sync incrementally, run over stdio or Streamable HTTP, and deploy with Docker or systemd.

## Agent benchmark

On a synthetic inbox, we fetched the last 10 messages from each of 8 chats. With `batch` and `select`, Gramgrep 1.5.0 (then named tg-mcp) returned all 80 IDs and message bodies in one tool call using **60–74% fewer tokens** than chigwell/telegram-mcp (4,006), dryeab/mcp-telegram (5,585) and fast-mcp-telegram (6,179), each in eight calls.

![Request and response tokens for 80 messages. Gramgrep batch used 1,602 tokens in one MCP call. chigwell/telegram-mcp used 4,006, dryeab/mcp-telegram 5,585 and fast-mcp-telegram 6,179, each in eight calls.](docs/assets/benchmark.svg)

We verified every result against the same inbox. Token counts include requests and response text (`o200k_base`). The server still reads each chat separately. These are scripted tool calls, not a model evaluation, and they exclude tool-discovery and JSON-RPC overhead. See [method and limits](benchmarks/README.md#method).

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

For a single message in one chat, chigwell used 66 tokens and Gramgrep used 114 with `batch`.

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

With Telegram Premium, set `TELEGRAM_TRANSCRIBE_ON_READ=true` in `~/.config/gramgrep/.env` for [voice transcripts](docs/guide.md#optional-speech-recognition) without an external API key; alternatively configure an OpenAI-compatible speech provider in [`.env.example`](.env.example).

Optional: install `ffmpeg` and `ffprobe` to extract video frames and audio.

## Permissions

Set `TELEGRAM_ALLOWED_CHAT_IDS` in your `.env` (`~/.config/gramgrep/.env`; Windows: `%USERPROFILE%\.config\gramgrep\.env`) to restrict access to [specific chats or forum topics](SECURITY.md#tool-and-account-access). For example, `TELEGRAM_ALLOWED_CHAT_IDS=-1001234567890:42,@team_channel,123456789`. Run `chats` once to see numeric IDs, or use a username. Your MCP client and its model can see the results.

By default, the agent can’t send or delete messages or mark chats as read. To let it save drafts, add this line to your `.env`, then restart the HTTP server or reconnect the stdio client.

```dotenv
TELEGRAM_EXPOSED_TOOLS=read-only+draft
```

> Draft a reply to Maya in my usual style. I’ll send it myself.

<details>
<summary>Where does my data go?</summary>

Gramgrep reads Telegram over MTProto and indexes messages locally in SQLite with FTS5. Default retention is 90 days. Check [sync coverage](docs/guide.md#mirror-and-batching) before relying on totals.

- Keep the config directory private. It contains credentials, sessions, and message data.
- A chat allowlist disables SQL. Narrowing it later leaves previously stored data on disk.
- If you configure a speech provider, Gramgrep can send it audio during transcription and full media inspection.
- Sending, editing, chat management, and webhooks require [separate permissions](docs/guide.md#optional-actions). `all` includes deletion.

[Security model](SECURITY.md) · [Configuration reference](.env.example)

</details>

## FAQ

### What is Gramgrep?

**Gramgrep** (formerly `tg-mcp`) is an open-source, self-hosted Telegram MCP server for AI agents. It connects to your personal Telegram account over MTProto using Telethon, exposes read tools for chats, topics, media and a local SQLite FTS5 mirror, and keeps write actions off until you enable them.

### Do I need a Telegram bot or a BotFather token?

No bot is required. Gramgrep signs in to your personal Telegram account using an API ID and hash from [my.telegram.org/apps](https://my.telegram.org/apps). It sees the same DMs, groups, channels and Saved Messages as you; bots cannot read that history.

### Which MCP clients work with Gramgrep?

Claude Code, Claude Desktop, Cursor, Codex, OpenCode, T3 Code, VS Code and other MCP-compatible clients. The installer sets up 28 clients automatically through add-mcp and adds T3 Code directly, or prints JSON settings for manual setup. Use stdio for one client or [shared Streamable HTTP](docs/deployment.md#streamable-http) for several.

### How do I search Telegram chats from Claude Code, Cursor or Codex?

Run the [one-command installer](#install), sign in to Telegram, choose your client and reconnect it. Then ask your agent, for example: “Who’s waiting for a reply on Telegram? Skip muted chats and quote each unanswered question.” It can search Telegram live with `search`, read context with `messages` and `batch`, or query the local SQLite mirror with `sql` as it syncs. See the [tool guide](docs/guide.md).

### Can my agent read Telegram voice messages, videos and documents?

With a transcription source configured, yes. Gramgrep uses transcripts cached by Telegram Premium (set `TELEGRAM_TRANSCRIBE_ON_READ=true`) or an OpenAI-compatible speech provider of your choice. It also renders labeled JPEG contact sheets and frame stills from videos (install `ffmpeg` and `ffprobe`), and previews PDF, text, code, Markdown, HTML, DOCX, XLSX and ZIP listings.

### Is Gramgrep free? Do I need Telegram Premium?

Gramgrep is open source under the MIT license and free to self-host. Telegram Premium is not required: voice-note transcription uses Telegram Premium if you opt in, or your own speech provider. Video frames and audio extraction need `ffmpeg` and `ffprobe`.

### Can Gramgrep send or delete messages?

Not by default. The `read-only` policy exposes only read tools. Drafts, sending, edits, reactions, chat management and webhooks require explicit opt-in through `TELEGRAM_EXPOSED_TOOLS`; `all` includes deletion. Set `TELEGRAM_ALLOWED_CHAT_IDS` to limit which chats and forum topics are visible. Restart the HTTP server or reconnect the stdio client after changing permissions.

### Can Gramgrep read several Telegram accounts?

Yes. Add accounts with `gramgrep auth --account work --env-file ~/.config/gramgrep/.env` and query them by label, or use `account="all"` on [supported tools](docs/guide.md#live-reads). Messages sync into a local SQLite FTS5 mirror with 90-day default retention and a local transcript cache.

### Is Gramgrep affiliated with Telegram?

No. This is `kxddry/gramgrep`, the self-hosted Python/Telethon server, formerly `tg-mcp`. It is not affiliated with Telegram. Other projects that use the former name `tg-mcp` or register as `telegram` are unrelated.

## Updates

Check with `gramgrep update` or `health(check_updates=true)`. [Back up your data](docs/updating.md#before-installing), then run `gramgrep update --apply`.

- **Standalone HTTP** from 1.6.1 onward shuts down cleanly and asks `Launch the server now? [Y/n]` after a successful upgrade. Use `--restart` to skip the prompt. If you're upgrading from 1.6.0 or earlier, stop and start the server yourself this time.
- **Stdio** clients own the server process. Disconnect before updating and reconnect afterwards.

[Upgrade guide](docs/updating.md) · [From 1.2 or earlier](docs/updating.md#from-12-or-earlier) · [Changelog](CHANGELOG.md)

## Uninstall

Run the **same [install command](#install)**, choose **2** and confirm with **y**. Pressing Enter at the confirmation cancels removal. **Your configuration, sessions and message history stay on disk.**

Disconnect stdio clients and stop managed services first. The installer can stop a single registered standalone HTTP server. It removes client entries it created if they still match, then removes the verified uv tool and launcher. T3 Code asks for approval again.

<details>
<summary>Direct uninstall for scripts and automation</summary>

These commands skip the confirmation. Append `-DryRun` or `--dry-run` to preview the paths without stopping a server.

**Windows**

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/kxddry/gramgrep/main/install.ps1))) -Uninstall
```

**macOS and Linux**

```bash
curl -fsSL https://raw.githubusercontent.com/kxddry/gramgrep/main/install.sh | bash -s -- --uninstall
```

</details>

Review manually added or changed entries and any cleanup warnings. To revoke access, end the matching session in Telegram under **Settings › Devices**. [Review the remaining private files](docs/updating.md#after-uninstalling) before deleting anything.

## Development

From a source checkout, run the folder example without a Telegram login.

```bash
uv sync --locked
uv run pytest -q -s -k readme_folder_demo
```

<details>
<summary>Run all checks</summary>

```bash
uv run ruff check gramgrep tests
uv run ruff format --check gramgrep tests
uv run ty check gramgrep
uv run pytest
```

</details>

[Architecture](SPEC.md) · [CI](https://github.com/kxddry/gramgrep/actions/workflows/ci.yml) · [Releases](https://github.com/kxddry/gramgrep/releases) · [LLM summary](llms.txt) · [MIT license](LICENSE)
