# Agent context and mirror performance

## Tokens per read

The same 30 short messages cost **3,519 tokens** in 0.4.0, **1,789** with the 0.5.0 default and **870** with `format="rows"`. All three totals include the request. Repeated keys and dates account for a larger share of a short conversation than of a long document. For a single message or an empty poll, the default avoids the extra column header.

| `messages` workload | 0.4.0 | 0.5.0 default | Default savings | 0.5.0 rows | Rows savings |
| --- | ---: | ---: | ---: | ---: | ---: |
| No messages after the last ID | 66 | 66 | 0% | 74 | −12.1% |
| One new message | 182 | 124 | 31.9% | 131 | 28.0% |
| 30 short messages | 3,519 | 1,789 | 49.2% | 870 | 75.3% |
| 30 long messages | 10,459 | 8,749 | 16.3% | 7,819 | 25.2% |
| One message with SQL code | 1,327 | 704 | 46.9% | 711 | 46.4% |
| 8 chats × 10 messages | 9,469 | 4,820 | 49.1% | 2,545 | 73.1% |
| 10 voice and video notes | 2,215 | 1,072 | 51.6% | 755 | 65.9% |

Two tasks can return less data when the caller knows which fields it needs.

- **Collect the 80 message IDs and texts.** An eight-step `batch` with `select` used 1,596 tokens in 0.4.0 and 1,645 in 0.5.0. The latter also returns eight continuation IDs alongside the step results. Direct `messages` with `select=["id","text"]` used 1,637 tokens, or 1,377 with `format="rows"`, including per-chat continuations.
- **Get a count after reading history.** Returning the source and the count used 3,594 tokens in 0.4.0. Hiding the source with `emit=false` used 127 tokens in 0.5.0. The same two steps ran in both cases.

In the three-account profile with all 15 tools and external speech configured, the tool array went from 4,097 tokens in 0.4.0 to 3,939 in 0.5.0 and 3,981 in 0.5.1. The patch adds a search-to-history example and a minimum PDF page number. It produces the same read totals as 0.5.0. Server instructions went from 137 to 31 tokens. A default `health` call went from 278 to 193 tokens. The `telegram://schema/brief` resource used 926 tokens for column names and query guidance, compared with 1,740 for `telegram://schema` including SQL definitions.

### Reproduce the token comparison

Run this command from a checkout with the [0.4.0 commit](https://github.com/kxddry/tdotme/commit/fda9f04b50bea26a8332dc6ab579482b9486dcac) in its Git history.

```sh
uv run benchmarks/tokens.py
```

The [runner](tokens.py) extracts the baseline to a temporary directory and runs the same [Rust fixture](../src/history/tests/pagination/token_bench.rs) against both versions. Each call uses a fresh offline profile, a temporary SQLite mirror and synthetic Telegram pages. The fixture replaces the history RPC and runs the server's normal `App::call` code. No Telegram sessions or live audio are used. The recorded run used the default Cargo test profile with Rust 1.100.1 on macOS 27.3 arm64.

The runner counts the compact JSON request (`name` and `arguments`) and the complete first response text block using `tiktoken` 0.14.0 with `o200k_base`. It normalizes `elapsed_ms` to zero when present and fixes the random boot ID. JSON-RPC framing, image tokens, model output and client formatting are outside this measurement. The catalog, server instructions and schema resource are measured separately because clients load them differently.

### Workloads and checks

- **Poll for changes.** Provide a known `after_id` for one chat and return either zero or one new message.
- **Short conversation.** Two speakers, 30 [Russian messages](conversation.tsv) and six replies. The middle column is the one-based line number of the parent, or zero. The long version appends the conversation text to every message to isolate the effect of longer bodies.
- **Eight chats.** The original [English inbox fixture](inbox.txt) has twelve incoming messages per chat. Read the ten newest in each chat. The runner compares all 80 messages in order and verifies the continuation ID for each direct history.
- **Voice and video notes.** Seven voice notes and three video notes in one forum topic. The runner checks the source, type, scope and grouped transcription request. No audio is uploaded.
- **Code.** A single message contains a 2,070-character preformatted block of SQL. The runner verifies the text and the range that identifies the code.
- **Projection.** Compare an eight-step `batch` selecting `id` and `text` with direct `messages` selecting those fields. This task only needs the ID, chat and body of each message.
- **Two-step count.** Read the 30-message conversation into an empty mirror, then count retained messages in that chat with SQL. The runner requires the same count from each version and checks that `emit=false` hides the source history.

For each unprojected history the runner checks message and chat IDs, account, text, author, timestamps, direction, replies, topics, links and attachment metadata. It expands tabular results before comparison and requires `format="full"` to match the entire normalized baseline response.

## Warm mirror reads over MCP

An agent looking up references can request just `chat_id` and `msg_id`, then fetch the conversations it needs. For the same 20 matches in a 100,000-message mirror, selecting only those IDs reduced the response text by **83.5%**. Any follow-up reads cost extra.

| Columns returned by `sql` | Median round trip | p95 | Median response text |
| --- | ---: | ---: | ---: |
| Chat ID, message ID, sender name, message text | 0.848 ms | 0.883 ms | 3,487 bytes |
| Chat ID, message ID | 0.803 ms | 0.818 ms | 577 bytes |

This run used tdotme 0.1.0 built with Rust 1.100.1 on macOS 27.3 (Apple M6, 12 cores, 16 GiB RAM). The stripped arm64 release executable was 29,629,456 bytes (28.3 MiB). Timings vary with machine load and cache state. Response savings depend on message length.

### Reproduce the timing run

Run from the repository root with the default Cargo target directory. The commands below use the local Cargo cache. For a fresh checkout with missing dependencies, use `--locked` in place of `--frozen` to let Cargo download them.

```sh
cargo build --frozen --release --bin tdotme --example mirror_bench
wc -c < target/release/tdotme
target/release/examples/mirror_bench target/release/tdotme
```

The [Rust example](../examples/mirror_bench.rs) creates a temporary profile and on-disk mirror. It launches `tdotme serve --offline --transport stdio` with an empty environment and update checks disabled. It needs no Telegram account or credentials.

### Memory and tool discovery

On the same machine, a separate release process used **15,408 KiB of resident memory** after initialization. This is a startup baseline. Connected accounts, sync, SQLite caches and media processing can raise memory use substantially.

To repeat the observation, start `tdotme serve --offline --transport stdio` with a fresh empty data directory and `TG_UPDATE_CHECK=off`. Have a stdio client initialize MCP and call `health` once. With the connection open, run `ps -p <server-pid> -o rss=` one second after the response. The measurement covers only the server process.

Run `cargo test --locked --test offline tool_contracts -- --nocapture` to measure the current catalog in bytes. This counts the tool array, including descriptions and input schemas. The profile's speech settings can affect the media tool description.

### What the timings cover

- **Workload.** One synthetic account has 100 chats with 1,000 messages each. Every hundredth message contains `rollout`. Both queries match that term via FTS5, join to `messages`, exclude deleted rows and take the 20 highest message IDs. The client checks every returned ID pair and rejects truncated results.
- **Sampling.** One client sends one request at a time to the same server. For each column selection in table order, it discards 25 warm-up calls and measures 501 calls. The p95 uses the nearest rank.
- **Timing.** The timer surrounds the Rust MCP client's `call_tool` call. It includes JSON-RPC encoding and decoding, both stdio transfers, server dispatch and SQLite work. It excludes fixture creation, indexing, process startup, the MCP handshake and client-side checks. This measures local `sql` calls only. Live Telegram search, sync and model inference are outside the benchmark.
- **Size.** The client counts UTF-8 bytes in the MCP text block, including the JSON result and metadata. Wire framing and escaping by the outer JSON-RPC layer are excluded. Token counts depend on the model.
