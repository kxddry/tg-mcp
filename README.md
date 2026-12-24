# tg-mcp

[![CI](https://github.com/kxddry/tg-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/kxddry/tg-mcp/actions/workflows/ci.yml)
[![Latest stable release](https://img.shields.io/github/v/release/kxddry/tg-mcp?label=stable&color=1687db)](https://github.com/kxddry/tg-mcp/releases/latest)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)](https://www.python.org/downloads/)
[![MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**Give your AI agent a searchable inbox across all your Telegram accounts.** It can dig through months of chat, follow a channel post into the comments and open the file that settled the argument. Read-only by default.

[Install](#install) · [Tool guide](docs/guide.md) · [Docker & systemd](docs/deployment.md) · [Upgrading from 1.2](docs/updating.md#from-12-or-earlier) · [Changelog](CHANGELOG.md)

> “Find the screen recording in the launch chat. What error flashed before the retry?”

![Four timestamped frames showing a 4K upload failing with HTTP 413, then a successful 1080p retry](docs/assets/inspect.jpg)

**HTTP 413 at 00:00.680.** The 124 MB upload failed. The 31 MB retry finished at 1080p.

This [recorded example](docs/assets/inspect.json) came from a synthetic clip in 1.3. The agent can go straight from a grid to the frame that matters. It can also read a short stretch of video frame by frame or line up speech with the screen.

```python
media(action="inspect", chat="me", msg_id=42)                                # Find scene changes
media(action="inspect", chat="me", msg_id=42, start_sec=0.5, end_sec=1, frames=8)
media(action="inspect", chat="me", msg_id=42, at_sec=0.68)                   # Open one sharp still
```

Use a tile's `time_sec` for the exact frame. A window, frame count or single timestamp keeps audio local. For [timed speech](docs/guide.md#optional-speech-recognition), add `timestamps=true` to a full inspection with a configured provider.

**New in [1.5.0](CHANGELOG.md#150-2026-12-24)** · Set `TELEGRAM_TRANSCRIBE_ON_READ=true` to include Telegram Premium voice transcripts in chat history. No external speech key is needed. See [speech settings](docs/guide.md#optional-speech-recognition).

## Install

Get [uv](https://docs.astral.sh/uv/), Git and an API ID and hash from [my.telegram.org](https://my.telegram.org/apps). Sign in with your Telegram user account by phone or QR. Install `ffmpeg` and `ffprobe` for video grids and audio extraction.

```bash
uv tool install git+https://github.com/kxddry/tg-mcp@v1.5.0
umask 077
mkdir -p "$HOME/.config/tg-mcp"
cd "$HOME/.config/tg-mcp"
tg-mcp init --account personal
tg-mcp doctor --offline
tg-mcp config --mode stdio --client t3-code
```

Paste the generated config into your MCP client. For Codex, Cursor, Claude Code or Claude Desktop, change the last argument to `codex`, `cursor`, `claude-code` or `claude-desktop`. The client starts the server.

Add another account with `tg-mcp auth --account work` in the same directory. For several clients, run [one HTTP server](docs/deployment.md#streamable-http) so each Telegram session has a single owner.

## Try asking

| Ask your agent | What it can use |
| --- | --- |
| “Which unread work threads need an answer? Skip muted topics. Quote the last question.” | `chats` and `messages` in one [read pipeline](docs/guide.md#mirror-and-batching) |
| “Find the latest budget across both accounts. Compare the XLSX with the number in the voice note.” | Live `search`, local full-text search, [file previews and transcription](docs/guide.md#inspect-media) |
| “Who changed the deadline? Check the pinned poll and the replies under the announcement.” | Votes, quotes, reactions and [channel comments](docs/guide.md#live-reads) |

The server keeps a **local SQLite + FTS5 mirror** and talks to Telegram over MTProto for fresh results. Retention defaults to 90 days. The mirror fills in over time, so check history coverage before treating a count as a total.

## Put a human in the loop

Nine read tools work out of the box. To let the agent write a reply that you review in Telegram, set this in `.env` and reconnect.

```dotenv
TELEGRAM_EXPOSED_TOOLS=read-only+draft
```

Sending, changing messages, managing dialogs and dispatching webhooks each have their own permission. **`all` includes deletion.** Restrict access to specific chats or forum topics with `TELEGRAM_ALLOWED_CHAT_IDS`. Configuring speech recognition lets the server send audio to your chosen provider. [Security model](SECURITY.md) · [All settings](.env.example)

## Updates

Browse [GitHub Releases](https://github.com/kxddry/tg-mcp/releases) for changes and upgrade notes. Ask the agent to call `health(check_updates=true)` or run `tg-mcp update` on the host. Read the installed notes at `telegram://changelog` or with `tg-mcp update --changelog`.

Only the local command `tg-mcp update --apply` installs code. [Back up first and follow the steps for your installation](docs/updating.md). On 1.2 or earlier, use the [one-time upgrade](docs/updating.md#from-12-or-earlier).

## Development

```bash
git clone https://github.com/kxddry/tg-mcp.git
cd tg-mcp
uv sync --locked
uv run ruff check tg_mcp tests
uv run ruff format --check tg_mcp tests
uv run ty check tg_mcp
uv run pytest
```

Tests use synthetic data and fake Telegram clients. [Architecture and contracts](SPEC.md) · [MIT license](LICENSE)
