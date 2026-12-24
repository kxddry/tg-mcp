# [![tg-mcp · Telegram for agents. Install tg-mcp](docs/assets/tg-mcp.svg)](#install)

**Give your agent the context that never made it into the issue.** tg-mcp lets Codex, Cursor, T3 Code, and other MCP clients search your Telegram accounts, follow replies, and read attachments. **Read-only by default.**

[**Install**](#install) · [Benchmark](#agent-benchmark) · [Examples](#try-it) · [Tools](docs/guide.md) · [Privacy](#permissions)

## Agent benchmark

> “Read the last 10 messages in each of these 8 chats. Keep the IDs so I can reply.”

**80 messages in one MCP call.** Selecting just IDs and text with `batch` used **60–74% fewer tokens** than the three other Telegram MCP servers we tested on this task.

![Request and response tokens for 80 messages. tg-mcp batch used 1,602 tokens in one MCP call. chigwell/telegram-mcp used 4,006, dryeab/mcp-telegram 5,585 and fast-mcp-telegram 6,179, each in eight calls.](docs/assets/benchmark.svg)

We gave each server the same eight synthetic chats and verified every ID and message body. The chart counts tool requests and response text with `o200k_base`. One MCP call still reads eight Telegram histories.

[**Full results**](benchmarks/README.md) · [Run it yourself](benchmarks/README.md#reproduce) · [Sample inbox](benchmarks/inbox.txt)

<details>
<summary>What saves tokens, and when does it help?</summary>

Each step in the `batch` call reads one chat. The server applies `select` before the result reaches the model. Here are the first two steps from the eight-chat request.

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

The regular `messages` tool can also read eight chats in one call. With senders, dates, links, and other metadata, that took **8,585 tokens**. For just one message in one chat, chigwell used **66 tokens** to our **114** with `batch`.

</details>

## Install

You’ll need [uv](https://docs.astral.sh/uv/), Git, and a Telegram account. Get your **API ID and hash** from [my.telegram.org → API development tools](https://my.telegram.org/apps). No bot token required.

**1. Install and sign in.** Run this in a macOS or Linux terminal. Enter your API credentials when prompted, sign in by phone or QR, and leave HTTP off for a single client.

```bash
uv tool install git+https://github.com/kxddry/tg-mcp@v1.5.0
umask 077
mkdir -p "$HOME/.config/tg-mcp"
cd "$HOME/.config/tg-mcp"
tg-mcp init --account personal
```

**2. Connect your agent.** By default, it can read all your cloud chats. You can [limit access](#permissions) before connecting. Run these commands in the same directory.

```bash
tg-mcp doctor --offline
tg-mcp config --mode stdio
```

Follow the printed instructions for **Codex**, **Cursor**, **T3 Code**, **Claude Code**, or **Claude Desktop**. Reconnect your client and it starts tg-mcp for you.

> [!TIP]
> **Try this first**<br>
> “Who’s waiting for a reply from me on Telegram? Check unread chats, skip muted ones, and quote the last unanswered question in each.”

<details>
<summary>Second account, multiple clients, or a server install</summary>

- **Another account** · Run `tg-mcp auth --account work` in the same directory and reconnect. Ask the agent to search both accounts.
- **Several clients** · Share [one authenticated HTTP server](docs/deployment.md#streamable-http). Only one process should own each Telegram session.
- **Self-hosting** · Follow the [Docker](docs/deployment.md#docker) or [systemd](docs/deployment.md#systemd) guide.

</details>

## Try it

### “Before you write the migration, check Telegram.”

> The issue says “delete a folder.” Did we agree to delete the files inside it too? Check the team chat, my DMs with Maya, and the spec she sent.

![The team chat asks whether deleting a folder deletes its files. Maya says to keep them in All Files. Her attachment storage.md specifies ON DELETE SET NULL.](docs/assets/decision.svg)

**Keep the files.** Maya confirmed it in a DM. Use `ON DELETE SET NULL` as specified in `storage.md` and test that the files still appear in **All Files** when the folder is gone.

<details>
<summary>See the three MCP calls behind this answer</summary>

Searching for “folder” finds the group question and a DM that says “About that folder question.” **The answer itself never mentions the word.** Reading the next two messages turns up Maya’s decision and the attached spec.

```json
[
  {"name": "search", "arguments": {"query": "folder"}},
  {"name": "messages", "arguments": {"chat": 101, "around_id": 42, "context_size": 2}},
  {"name": "media", "arguments": {"action": "inspect", "chat": 101, "msg_id": 44}}
]
```

The [demo test](tests/test_docs_contract.py) runs each call through the read-only MCP server with fictional chats and a Markdown attachment. Your agent interprets the results. [Run the example offline](#development).

</details>

### More prompts

| Task | Ask your agent |
| --- | --- |
| [Client call](docs/guide.md#live-reads) | “What did we promise in the group, what did the client send privately, and what do I still owe them?” |
| [Gift ideas](docs/guide.md#mirror-and-batching) | “What has Dad mentioned wanting lately? Quote him and check whether he already bought it.” |
| [Repair bill](docs/guide.md#inspect-media) | “Compare the estimate with the mechanic’s voice notes. Which parts are missing from the price?” |
| [Bug report](docs/guide.md#find-a-moment-in-a-video) | “Find the tester’s screen recording. Show me the frame just before the app froze.” |
| [Year in review](docs/guide.md#mirror-and-batching) | “Which group chats took off this year? What phrases did I pick up? Tell me where the history has gaps.” |

**Voice notes** · With Telegram Premium, set `TELEGRAM_TRANSCRIBE_ON_READ=true` in your `.env` to get transcripts in chat history without an external API key. [Other speech options](docs/guide.md#optional-speech-recognition)

**Video** · Install `ffmpeg` and `ffprobe` for frame inspection and audio extraction.

## Permissions

**You decide which chats your agent can read.** Set `TELEGRAM_ALLOWED_CHAT_IDS` in `~/.config/tg-mcp/.env` to restrict access to [specific chats or forum topics](SECURITY.md#tool-and-account-access). Your MCP client and its model can see the results.

By default, the agent can’t send messages, delete them, or mark chats as read. To let it **leave a draft in Telegram for you to review**, add this to the same file and reconnect.

```dotenv
TELEGRAM_EXPOSED_TOOLS=read-only+draft
```

> “Read my last few replies to Maya and draft a short update in my style. I’ll send it myself.”

<details>
<summary>Where does my data go?</summary>

- **Chat access** · A chat allowlist disables SQL. Tightening access later leaves previously stored data on disk.
- **History** · tg-mcp reads live over MTProto and builds a local SQLite + FTS5 index with 90 days of retention by default. It fills in over time. Check [history coverage](docs/guide.md#mirror-and-batching) before relying on totals.
- **Private files** · Protect the configuration directory. It holds credentials, Telegram sessions, and local message data.
- **Audio** · Configuring a speech provider lets tg-mcp send audio to it, including during full media inspection.
- **Actions** · Sending, editing messages, managing chats, and dispatching webhooks need [separate permissions](docs/guide.md#optional-actions). `all` includes deletion.

[Security model](SECURITY.md) · [Configuration reference](.env.example)

</details>

## Updates

Run `tg-mcp update` to check for a release or ask your agent to call `health(check_updates=true)`. Only the local `tg-mcp update --apply` command installs an update.

[Back up first](docs/updating.md#before-installing) · [Upgrading to 1.5](docs/updating.md#from-14-to-15) · [From 1.2 or earlier](docs/updating.md#from-12-or-earlier) · [Changelog](CHANGELOG.md)

## Development

Run the demo without Telegram credentials. The test prints the three pieces of evidence your agent would see.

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
