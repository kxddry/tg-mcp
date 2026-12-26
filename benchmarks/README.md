# How much context does a Telegram read take?

[README](../README.md) · [Run it yourself](#reproduce) · [Messages](inbox.txt) · [Raw counts](results.json)

An agent has eight chat IDs. It needs the last ten messages from each, with enough information to quote a message or reply to it later. **Every server returned the same 80 messages.** We checked each chat ID, message ID, and body. The difference is how much else the agent has to read.

> These measurements were taken on 24 December 2026, when Gramgrep was still named `tg-mcp` (release 1.5.0). The benchmark tools and tested code are the same.

![One gramgrep batch used 1,602 tokens. The other three servers used 4,006 to 6,179 tokens across eight calls.](../docs/assets/benchmark.svg)

## Eight chats, ten messages each

Measured on 24 December 2026 with Python 3.13.18 and [tiktoken](https://github.com/openai/tiktoken) 0.14.0, using `o200k_base`. Lower counts are better for this task.

| Server and tool | MCP calls | Request tokens | Response tokens | Total |
| --- | ---: | ---: | ---: | ---: |
| **gramgrep** · `batch` with `select` | **1** | 243 | 1,359 | **1,602** |
| chigwell/telegram-mcp · `get_messages` | 8 | 160 | 3,846 | 4,006 |
| dryeab/mcp-telegram · `get_messages` | 8 | 112 | 5,473 | 5,585 |
| fast-mcp-telegram · `get_messages` | 8 | 152 | 6,027 | 6,179 |
| gramgrep · `messages` with all eight chats | 1 | 46 | 8,539 | 8,585 |

**Batching saves calls. Selecting fields saves tokens.** Both gramgrep runs read all eight histories in one MCP call. Selecting `id` and `text` cost 197 extra request tokens and saved 7,180 response tokens. If your task needs timestamps, sender profiles, or links, those extra fields can be useful. Ask for the ones you need.

The README compares the first row to each of the other servers. For example, `1 − 1,602 / 4,006 ≈ 60%`. The last row shows what happens if the agent skips field selection.

## When does it pay off?

Each column uses the same scoring rule. The first number is the number of chats and the second is the number of messages per chat.

| Server and tool | 1 × 1 | 1 × 10 | 8 × 1 | 8 × 10 |
| --- | ---: | ---: | ---: | ---: |
| gramgrep · `batch` | 114 | **250** | **529** | **1,602** |
| chigwell/telegram-mcp | **66** | 499 | 539 | 4,006 |
| dryeab/mcp-telegram | 135 | 699 | 1,088 | 5,585 |
| fast-mcp-telegram | 102 | 779 | 815 | 6,179 |
| gramgrep · `messages` | 227 | 1,156 | 1,178 | 8,585 |

For a single message, chigwell's plain text format wins. With one message in each of eight chats the gap between the two lowest totals is only ten tokens. The advantage grows when the same metadata repeats across many short messages. Long messages would make the relative savings smaller.

## Tool discovery

A client that sends an entire tool catalog to its model may spend context before the first call. We counted the default MCP tool definitions separately because clients can cache them, filter them, or load them on demand.

| Server | Default tools | Catalog tokens |
| --- | ---: | ---: |
| dryeab/mcp-telegram | 9 | 2,465 |
| gramgrep | 9 | 2,595 |
| fast-mcp-telegram | 9 | 6,693 |
| chigwell/telegram-mcp | 181 | 53,591 |

These catalogs cover different capabilities. For example, gramgrep defaults to read-only access. chigwell exposes its full set by default and [supports narrower presets](https://github.com/chigwell/telegram-mcp/blob/97be3583c30b20e7f26e49803a1f6b71b5c4af13/telegram_mcp/runtime.py#L420-L460).

## Method

1. **Start with known chat IDs.** The [fixture](inbox.txt) contains eight fictional private conversations, each with twelve incoming, one-line English messages. For the one-chat runs we use the first conversation. No chat discovery, stored checkpoints, or prefilled mirror.
2. **Call the actual tools.** Each [worker](worker.py) builds the same Telethon messages and invokes the project's registered MCP tools in memory. A fake Telegram client supplies history. Each adapter uses a fresh process and an empty working directory. We leave response formatting to each server.
3. **Check the answer before counting it.** The worker parses a copy of the results and matches every chat ID, message ID, and complete text against the expected newest messages. For single-chat calls the request identifies the chat. Order can differ. Missing, duplicated, stale, or altered messages fail the run.
4. **Count the exchange.** For each call, count compact JSON for `{"name": …, "arguments": …}` plus each original MCP text block exactly as returned, including whitespace. Sum across calls. For discovery, count the compact JSON array of registered tool definitions with wire names and unset optional fields omitted.

These are scripted tool calls on synthetic data. The counts exclude JSON-RPC envelopes, duplicate structured content, server instructions, the user prompt, model reasoning, and generated answers. They measure neither a model's ability to pick the best tool nor billed tokens, latency, or Telegram API requests. Parallel calls can share a model turn.

## Versions and call choices

The comparison covers three open-source Python servers that expose personal-account history over MCP using Telethon. We used the high-level history tools at the linked revisions. These are concrete call plans, not a search for the theoretical minimum across every API.

| Snapshot | Adapter | Call plan |
| --- | --- | --- |
| [gramgrep 1.5.0](https://github.com/kxddry/gramgrep/tree/6f09f0620c6a09fbb89e8e4c26fad0a7b9c34abf) | [local.py](local.py) | One `batch` step per chat, up to eight, with `select: ["id", "text"]`. The control uses `messages(chats=…, limit=…)`. |
| [chigwell/telegram-mcp 3.5.50](https://github.com/chigwell/telegram-mcp/blob/97be3583c30b20e7f26e49803a1f6b71b5c4af13/telegram_mcp/tools/messages.py#L774) | [chigwell.py](chigwell.py) | `get_messages(chat_id, page_size)` per chat. Its [incremental batch tool](https://github.com/chigwell/telegram-mcp/blob/97be3583c30b20e7f26e49803a1f6b71b5c4af13/telegram_mcp/tools/events.py#L879) reads forward from per-chat checkpoints. We only have chat IDs. |
| [dryeab/mcp-telegram 0.1.11](https://github.com/dryeab/mcp-telegram/blob/653a1ed43c4927b28b4060e6759d3c4009d5ea00/src/mcp_telegram/server.py#L229) | [dryeab.py](dryeab.py) | `get_messages(entity, limit)` per chat. Omit the limit when the default of ten applies. |
| [leshchenko1979/fast-mcp-telegram 0.47.1](https://github.com/leshchenko1979/fast-mcp-telegram/blob/bf055a618f6e8fc2cb8740fb4cb137916d49a906/src/server_components/tools_register.py#L352) | [fast.py](fast.py) | `get_messages(chat_id, limit)` per chat. |

## Reproduce

From the repository root on macOS or Linux, with Git and [uv](https://docs.astral.sh/uv/) installed, run the following command.

```bash
uv run benchmarks/run.py
```

The [runner](run.py) fetches and runs third-party source at the pinned commits using each project's lockfile. It uses this checkout for gramgrep. The first run needs network access to GitHub, package indexes, and the tokenizer vocabulary. No Telegram account, model, or API key is required.

Inspect `build/benchmarks/local-8x10.json` for the complete tool definitions, request, and returned text. The other traces follow the same naming convention. Compare your totals against the published [snapshot](results.json).

```bash
diff -u benchmarks/results.json build/benchmarks/results.json
```

Server updates and variable runtime metadata such as `elapsed_ms` can change counts. To reproduce the published run after further development, use the revision of this report with the matching gramgrep source.
