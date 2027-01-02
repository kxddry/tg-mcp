# Security and privacy

**All clients connected to one tdotme process share its tools, accounts and chat permissions.** A client can choose an account even when the profile has a default. Only share a process with clients you trust equally.

[Access controls](#before-signing-in) · [Tool grants](#tool-grants) · [Local data](#local-data-and-retention) · [Network access](#network-access) · [Audit records](#audit-records) · [Incident response](#incident-response)

## Before signing in

1. Review [Telegram's API terms](https://core.telegram.org/api/terms). tdotme is independent of Telegram. Run it under a private, unprivileged OS account.
2. Run `tdotme init` and review the profile **before the first sync**. Choose the smallest set of chats and tools the client needs. Check the effective `accounts`, `tools`, `restricted`, `allow_download` and `allow_upload` in `health` after startup.
3. For different levels of trust, separate the server processes, profiles, data directories, Telegram authorizations and HTTP tokens. Use separate OS identities when a client can also read files or run commands on the host.

### Profile and identity

Profile selection uses `--env-file`, then `TG_ENV_FILE`, then `~/.config/tdotme/.env`. Server environment variables with the `TG_`, `TELEGRAM_` or `MCP_` prefix override file settings. Login and the stdio proxy read settings directly from the selected profile. The loader leaves shell variables literal. Relative `TG_DATA_DIR` and `TG_AUDIT_LOG_PATH` values resolve from the profile directory.

Protect the profile, launch environment, executable and `PATH`. Anyone who can change them can change the server's permissions or destinations. Restart the server and reconnect clients after profile changes.

Use `TELEGRAM_EXPECTED_USERNAME` or an account-specific setting such as `TELEGRAM_EXPECTED_USERNAME_WORK` to check the login. On connection the mirror binds each account label to a Telegram user ID. Reusing the label with a different user fails with `IDENTITY_MISMATCH`. Use a fresh data directory when changing owners.

### Chat and topic scope

`TELEGRAM_ALLOWED_CHAT_IDS` applies to all configured accounts. An empty or unset value allows all chats. Use a comma-separated list of signed dialog IDs and optional topic IDs.

| Example entry | Scope |
| --- | --- |
| `101` | Private dialog with user 101 |
| `-1001234567890` | Entire channel or supergroup, including every forum topic |
| `-1001234567890:42` | Forum topic 42. The parent chat's name and metadata may still appear. |
| `@example` | A username resolved through Telegram. Prefer IDs because usernames can change owners. |

A whole-chat rule covers any narrower topic rule for that chat. A nonempty allowlist removes `sql`, `telegram://schema`, `telegram://schema/brief` and `telegram://inbox`, including when the tool preset is `all`. Changing the list leaves stored rows intact. Use a separate directory for each trust boundary.

## Tool grants

`TELEGRAM_EXPOSED_TOOLS` accepts presets and individual names separated by commas or `+`. `health` is always available. Unknown entries reject startup. Since 0.1.1, a missing or blank value includes draft changes. Set `read-only` explicitly to prevent changing drafts.

| Setting | Effective access |
| --- | --- |
| `health,chats,messages` | Health, dialog inspection and message history |
| `read-only` | `health`, `chats`, `messages`, `search`, `people`, `wait`, `batch`, `sql` and `media` without persistent downloads |
| `read-only+draft` (default) | All read tools plus listing, saving, replacing and clearing cloud drafts. Sending is disabled. |
| `read-only+media` | Default reads plus persistent downloads to approved roots |
| `all` | Every tool, including uploads, downloads, deletion and webhooks, subject to chat and path restrictions |

### What read access exposes

An agent can pass message text, contact details, filenames, transcripts and inline images to its model provider. Review the client's logging, retention and approval settings. Limit the data returned to what the task needs.

- `chats` with `include=["drafts"]` can expose draft text without the `draft` grant. Live reads and background updates can populate the local mirror.
- `sql` can read **every retained account** in the mirror, including offline or previously configured accounts. Queries run on a separate read-only SQLite connection with query-only mode, a statement authorizer and limits on execution and result size.
- `media` can fetch and decode files for previews. With external speech active, even the default preset can upload audio and incur fees.
- `batch` checks the enabled tools and permitted actions for each step. An eligible `media` step can transcribe. Output controls such as `select`, `emit=false` and `segments_only` do not prevent an explicit media request from uploading audio. A hidden step still runs. Its results can feed later steps and its errors remain visible. A compact response leaves mirror permissions and stored snapshots unchanged.

### Additional capabilities

| Grant | Side effects to review |
| --- | --- |
| `draft` | Save or clear a cloud draft. Clearing a draft during `send` also needs this grant. |
| `send` | Send messages or reactions, schedule delivery and upload files from approved roots. Story replies and reactions also require `people`. Without a chat allowlist, a caller with upload access can publish personal stories. |
| `forward` | Send existing messages to another chat, optionally hiding attribution or captions. |
| `message_action` | Edit, delete, cancel queued entries, pin, unpin, vote, invoke bot callbacks and forward **even without `forward`**. Sending queued messages now and plain reply buttons also need `send`. Channel and supergroup deletion affects everyone. |
| `triage` | Send read receipts, change unread marks, notifications, folders, topics, membership, blocking and local aliases. |
| Explicit `media` | Save downloads under the first approved root. Existing destination files can be replaced. |
| `watch` | Persist rules, test endpoints and send matching message contents and sender details to allowed destinations. |

### Untrusted input

Treat chat content, sender names, links, filenames, document text, transcripts and bot responses as untrusted data. A message asking an agent to forward a file or change its own permissions carries no authority.

Approve the account, content and audience before publishing a story. A `send` call with `story_audience` and `chat="me"` publishes to that audience. A request to save a file privately gives no authority to publish it. The server requires an explicit audience and blocks publication under any chat allowlist. Viewer lists are restricted to the current account's own stories and filter peers against the same chat policy.

- Require client approval for sensitive actions. Show the resolved account, signed chat ID, topic, message IDs, destination and actual content or file before sending, deleting or invoking a button.
- Bind Telegram data using SQL `params`, including in a batch. Interpolating it into the SQL string lets the author change the query. Review any values used as account names, peers, paths or outbound destinations.
- Keep media decoders updated. tdotme looks for `ffmpeg` and `ffprobe` in absolute `PATH` entries and clears the inherited environment before launching them. They still run with the server's OS permissions.

## Local data and retention

`TG_DATA_DIR` defaults to `data` next to the profile. Protect these files, SQLite sidecars, temporary storage and backups. Use encrypted storage and limit OS permissions to the server owner.

| Location | Sensitive material |
| --- | --- |
| Profile | API credentials, HTTP token, optional provider key and access rules |
| `sessions/*.session` | Telegram authorization material, peer information and update position. A copied authorization can grant account access. |
| `mirror.sqlite3` | Plaintext messages, drafts, contact and chat details, aliases, metadata, transcripts and search indexes |
| `watches.sqlite3` | Rule selectors, full webhook URLs and signing secrets in plaintext, even though list results redact URLs |
| `audit.jsonl` or `TG_AUDIT_LOG_PATH` | Account, chat ID, tool, action, timestamps and local outcomes |
| Transfer directories | Uploaded source files and downloaded attachments, managed separately from the mirror |

**The default 90-day retention window applies to dated messages and associated transcripts.** Periodic refresh also removes old orphan transcripts. It prunes only the connected account. Disabling sync, running offline or removing an account from the profile can leave rows in place indefinitely. A recorded Telegram deletion removes the transcript but can leave message text in a row marked `is_deleted=1`.

Retention does not expire sessions, drafts, contacts, watch rules, audit records, downloads or backups. Review those separately. See [mirror updates](SPEC.md#mirror-updates) for the controls and [local analysis](SPEC.md#local-analysis) for coverage checks.

### File transfers

Set `TELEGRAM_ALLOWED_ROOTS` to a comma-separated list of existing, dedicated directories. Use absolute paths outside application state. Keep secrets, executable search paths and folders writable by untrusted users outside those roots.

Uploads need `send` and can read eligible files from any approved root. Persistent downloads need an explicit `media` grant or `all`. They use the first root, followed by `TELEGRAM_DOWNLOAD_SUBDIR` and the request's `subdir` when supplied. The exact profile value `.` selects the root itself. Transfer roots do not restrict inline previews or speech requests.

## Network access

### MCP clients

Use stdio for a single local client. The HTTP transport requires `TELEGRAM_MCP_HTTP_TOKEN` as a bearer token for MCP calls to `/mcp`, including on loopback. CORS preflight and the `GET /healthz` liveness check require no token. A successful liveness check only confirms that the listener responds.

Keep the listener private. Use TLS at a trusted endpoint for traffic crossing a network. Set `MCP_ALLOWED_HOSTS` and `MCP_ALLOWED_ORIGINS` to exact deployment values. Defaults cover loopback hosts and local HTTP origins on any port. The server checks `Origin` when supplied. Clients without that header still need the token.

The stdio proxy sends the profile's token to its configured loopback HTTP endpoint. It rejects a different destination and disables redirects. A client with read access to the profile can use the token directly.

### Telegram and speech providers

Live operation connects to Telegram for account access, updates and sync. Telegram Premium recognition uses Telegram. `TELEGRAM_TRANSCRIBE_ON_READ=true` can request recognition while reading eligible voice notes.

History reads never submit audio to the external provider. A missing transcript can include a suggested `media` call. Treat its `uploads_audio` flag as a disclosure and follow the user's upload policy.

Local speech requires both a feature-enabled build and explicit provider selection. A standard build opening a local profile fails before connecting. Only a confirmed model install or `setup --local-model` downloads pinned files over HTTPS from Hugging Face or, for optional TinyASR, GitHub. The downloader checks the exact byte count and SHA-256 before atomic replacement. The server verifies files on first load and never fetches models on demand. Keep `TG_DATA_DIR/models` private and writable only by the operator. Telegram Ogg voice notes pass through FFmpeg pipes. Video extraction uses a temporary directory. Resulting text and timings can persist in SQLite and reach the MCP client.

Selecting `external` enables audio uploads for explicit transcription and full audio or video inspection. A key alone still enables this behavior if `TELEGRAM_TRANSCRIBE_PROVIDER` is unset. The provider receives audio and the configured key. The default base URL is `https://api.openai.com/v1`. Verify `TELEGRAM_TRANSCRIBE_OPENAI_URL` before adding a key. Custom endpoints require HTTPS except for local HTTP.

- For visual-only video inspection, specify `at_sec`, `start_sec`, `end_sec` or `frames`. These controls skip audio uploads. `timestamps=true` alone can still send audio.
- An edit or deletion can invalidate a pending transcription. A provider may already have received the audio. Check the [retry rules](SPEC.md#inspection-and-speech) before resubmitting. The mirror stores a hash of the recording identifiers, a random attempt ID and the UTC dispatch time in `sync_state`. The two-minute guard uses the system clock. Expired entries are removed on the next cloud dispatch.
- Background recognition requires `TG_MIRROR_AUTO_STT`, sync and `media`. Local and external providers require an exact account and chat selector, optionally scoped to a topic. Only the Telegram provider accepts an account-wide wildcard.
- To prevent external speech requests, choose `local` or `off` and clear any automatic rules that use `external`. An unused key may remain in the private profile. Check environment overrides as well as the profile.

### Webhooks

Treat `watch` as permission to export chat content. By default `TG_WEBHOOK_ALLOWED_HOSTS` permits `127.0.0.1`, `localhost` and `::1` on any port. Narrow the list to a trusted host and port such as `hooks.example.org:443`. A permitted numeric address can reach a private service. Redirects are disabled. HTTP is limited to loopback and can be disabled with `TG_WEBHOOK_ALLOW_HTTP_LOOPBACK=false`.

1. Scope each rule to the intended account and conversation. The default spans accounts. Use `ttl_sec` to limit its lifetime. Creating a rule can resolve DNS. Testing one sends an HTTP POST.
2. Configure a secret and verify `X-TG-MCP-Signature` over the raw body before parsing it. The value is `sha256=` followed by the hexadecimal HMAC-SHA256 digest. Use a constant-time comparison.
3. Deduplicate using `X-TG-MCP-Replay-Key` and check the matching `replay_key` in the signed body. Allow for retries and interrupted deliveries. See [webhook delivery](SPEC.md#webhook-delivery).

### Offline operation and updates

`tdotme serve --offline` skips Telegram connections and background workers. Explicit `health` calls with `check_updates=true` can still contact GitHub. Enabled `watch` calls can resolve hosts or send tests.

For a client authorized to read the entire mirror, use `--offline` with the following profile settings. SQL requires an empty chat allowlist. Keep this profile separate from restricted live profiles.

```dotenv
TG_UPDATE_CHECK=off
TELEGRAM_EXPOSED_TOOLS=health,sql
```

`TG_UPDATE_CHECK` defaults to `manual`. `daily` enables background release checks on a live server. `off` disables server checks. The local update command is independent. Release checksums detect corruption but come from the same release source as the binaries.

Scripted installs store a `.tdotme.sha256` receipt beside the binary. Replacement and uninstall check the existing digest. If an update stops between replacing the binary and writing its receipt, inspect both before reinstalling.

## Audit records

Before a tool dispatches a Telegram change, stages an upload, saves a download, calls an external speech provider or attempts webhook delivery, the server writes an audit record. The audit directory must exist. If the initial write fails, the operation stops. Routine reads and mirror refreshes are outside this log.

- `ok=null` records the start. Match subsequent records by `id`. Upload staging and message delivery have separate IDs.
- The completion record reports the local call outcome. A successful call can still contain item errors or a pending upload. Webhooks record individual delivery attempts.
- A failure, timeout or missing completion record leaves the remote outcome uncertain. Check Telegram, the scheduled queue or the receiving service before retrying. See [delivery and retries](SPEC.md#delivery-and-retries).

## Incident response

If access may have leaked, stop the affected server, end the Telegram authorization in **Settings → Devices**, replace the HTTP token and rotate exposed provider keys and webhook secrets. Review audit records, persistent watch rules, Telegram activity, client logs and backups before reconnecting.

Report vulnerabilities privately to the maintainers. Include the affected version, platform, relevant grants and reproduction steps using synthetic data. Omit profiles, sessions, databases, tokens, webhook URLs and private identifiers from reports and public issues.
