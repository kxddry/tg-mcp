# Updating Gramgrep

Stable releases use `vMAJOR.MINOR.PATCH` tags in [kxddry/gramgrep](https://github.com/kxddry/gramgrep/tags). The server can check for updates. The operator decides when to install them.

## Check the running server

- `health()` and `telegram://health` return `data.updates` with the running version, mode, check time, latest known version and status. Ordinary reads use local state.
- `health(check_updates=true)` asks GitHub for public tags. A successful check includes the commit ID and a link to the source. When an update is available, `changelog_url` points to the notes at that commit.
- `telegram://changelog` and `gramgrep update --changelog` read the notes **bundled with the installed version**. They work offline.
- `gramgrep update --check --json` runs an independent check from the command line. It needs no Telegram login or environment file. A successful check exits 0 even if a newer version exists. Check `status` for `available`. Errors exit 1.

| `TG_UPDATE_CHECK` | Server behavior |
| --- | --- |
| `manual` (default) | Check only on an explicit `health(check_updates=true)` request. |
| `daily` | Also check in the background on startup and every 24 hours. Log available updates. |
| `off` | Disable GitHub access for server update checks, including explicit requests. |

The server shares one check across concurrent calls. It caches successes for an hour and failures for five minutes. Checks publish a change to subscribers of `telegram://health`. A restart clears the cache. Status is `not_checked`, `disabled`, `unavailable`, `up_to_date`, `available` or `ahead`. A development build can be ahead of the latest tag.

## Before installing

1. Read the [changelog](../CHANGELOG.md). Check the configured tools and the data paths in your environment file.
2. Disconnect stdio clients. Stop services through their manager. For a live standalone HTTP server, use a consistent online backup or stop the server before copying its files. Keep each session under one process.
3. Save a private backup of your configuration, session files and databases. Use the actual paths from your configuration. On Windows, after all processes have stopped, copy the entire `$HOME\.config\gramgrep` directory, including SQLite sidecars, to a private location. Back up any custom paths separately. On macOS or Linux with the default `data/` layout and SQLite CLI, run the following.

```bash
set -euo pipefail
umask 077
backup="$(mktemp -d "$HOME/gramgrep-backup.XXXXXXXX")"
for db in mirror.sqlite3 watches.sqlite3; do
  if [[ -f "data/$db" ]]; then
    sqlite3 -readonly "data/$db" ".backup '$backup/$db'"
    sqlite3 -readonly "$backup/$db" 'PRAGMA integrity_check'
  fi
done
printf 'Database backup in %s\n' "$backup"
```

This example copies only the databases. Keep backup directories outside all transfer roots. Check for `ok` from each integrity check.

## Install from 1.3 onward

Use the same OS user and tool directories as the original installation.

**Coming from tg-mcp 1.x?** Gramgrep 2.0 uses a new command and default configuration folder (`~/.config/gramgrep`). Run the current installer, then pass your existing file with `--env-file ~/.config/tg-mcp/.env` or copy it to `~/.config/gramgrep` and reconnect. The old `tg-mcp` tool stays separate until you remove it.

On Windows from 1.6.0, macOS and Linux, run these commands in PowerShell or your shell.

```bash
gramgrep update
gramgrep update --apply
gramgrep --version
gramgrep doctor --offline --env-file "$HOME/.config/gramgrep/.env"
```

The command returns `updated` in JSON mode only after checking the new executable's version. On Windows, keep the terminal open while uv replaces the running launcher. If the upgrade fails, check `gramgrep --version` and the error before restarting. Restoring a missing launcher does not roll back dependency changes.

For a Git checkout, use `.\.venv\Scripts\gramgrep.exe` on Windows or `.venv/bin/gramgrep` on macOS and Linux in place of `gramgrep`. The updater accepts a clean `main` branch with the official origin. It checks the annotated or lightweight tag target, verifies project metadata, fast-forwards to the selected commit and runs `uv sync --locked --inexact`. It refuses to overwrite ignored files. If Git advanced but dependency sync failed, fix the reported problem and rerun `uv sync --locked --inexact` before starting the server.

For standalone installations, the updater verifies the uv environment, launcher and installation source. New installations use the official archive pinned to the commit in the GitHub tags response. Older Git-based installations also verify the remote tag with Git and keep the original installation method. Custom tool environments, other package managers and containers need a manual install or [image rebuild](deployment.md#docker). `--apply` leaves the current installation alone if the version is the same or newer. It can restart a standalone HTTP server as described below.

### Restart a standalone HTTP server

If you're upgrading from 1.6.0 or earlier, stop the server yourself before updating and start it again afterwards. Once the running server and updater are both on 1.6.1 or later, use the same OS user, installation and shell settings for the update.

1. Run `gramgrep update --apply`. The updater checks the release and installation first. If a newer release is available, it asks the running HTTP server to close. Uvicorn drains requests and the server closes Telegram sessions and SQLite stores before installation begins.
2. After verifying the installed version, the updater asks `Launch the server now? [Y/n]`. Press Enter to start the new server in the background with the original working directory, environment file, host, port and log level. The updater waits for Uvicorn to bind. Check account connectivity with `health()`.
3. Use `gramgrep stop` to shut down the background server. To see logs in your terminal, run your original `gramgrep serve` command again.

Use `gramgrep update --apply --restart` to skip the question or `--no-restart` to leave the server stopped. Scripts and `--json` default to restarting a previously running server. A stopped server stays stopped. The JSON report includes `server` when a restart was considered. Values are `restarted`, `stopped` and `restart_failed`. If installation succeeded but startup failed, the CLI reports `status="updated"` and exits 1. Check for an existing process before starting another copy after a timeout.

If multiple servers share the installation, stop them separately. Stdio clients, systemd and containers manage their own processes. Use [the deployment guide](deployment.md) for those setups. If the upgrade fails after shutdown, check the installed version and dependencies before restarting.

### From 1.4 to 1.5

Back up both databases. The first start adds `origin` and `telegram_text` to the mirror's `transcripts` table and `kinds` to the watch store. Existing transcripts remain searchable. [Telegram Premium voice recognition](guide.md#optional-speech-recognition) is opt-in.

Review `triage` access before upgrading. It now covers joining, leaving, blocking and unblocking. After restarting, refresh tool discovery and check `watch(action="list")`. Existing watches and calls to `wait` default to new messages only. Recreate watches that need reactions with `kinds=["new","reaction"]`. For all four event types, use `kinds=["new","edit","delete","reaction"]`.

### From 1.3 to 1.4

The first startup adds two nullable columns to `transcripts`. Existing text and sync coverage stay in place. New video grids may contain fewer tiles when scenes repeat. Use `frames=2..16` if downstream code requires evenly spaced samples. Refresh discovery to see the new media arguments.

Check `health().data.transcribe.timestamp_model` before requesting timed speech. For a provider that needs a separate model, set `TELEGRAM_TRANSCRIBE_TIMED_MODEL` as described in the [guide](guide.md#optional-speech-recognition). Keep existing permissions and background speech settings unless you intend to change them.

## From 1.2 or earlier

The `update` subcommand first shipped with 1.3. Complete the [backup steps](#before-installing), then set the shell variable `tag` to the [release tag](https://github.com/kxddry/gramgrep/releases/latest) you want to install, including its leading `v`.

- Set `TELEGRAM_EXPOSED_TOOLS=read-only` for the first start. An explicit `all` now enables deletion, forwarding, bot interactions and dialog changes. Enable `watch` by name if you need existing watches to resume.
- For a uv tool, run `uv tool install "git+https://github.com/kxddry/gramgrep@${tag:?Set the release tag first}"`.
- For a clean Git checkout on `main` with the official origin, run the following from the repository root.

```bash
git fetch origin "refs/tags/${tag:?Set the release tag first}:refs/tags/$tag"
git merge --ff-only --no-overwrite-ignore "refs/tags/$tag^{commit}"
uv sync --locked
.venv/bin/gramgrep --version
```

Regenerate old `uvx` stdio snippets with `gramgrep config --mode stdio --env-file /absolute/path/to/.env` from the installed environment. A new snippet launches the installation you just updated. Use an absolute `TG_DATA_DIR` to keep the same mirror when the client changes working directories.

## After installing

Run `doctor --offline` with your environment file. Reconnect the stdio client or start the service, then refresh discovery and check `health()`. Upgrading from 1.2 or earlier migrates the mirror and rebuilds full-text search in a transaction. The first complete scan establishes dialog membership. Coverage stays conservative after pruning, and missing metadata returns as messages are read again.

For rollback, stop the server. Reinstall the previous tag in a clean environment and restore its matching database backup before connecting it to Telegram. Keep the failed upgrade's database and WAL sidecars together for diagnosis.

## After uninstalling

The [uninstaller](../README.md#uninstall) leaves uv, Python, your shell profile and Telegram data in place. It uses the local npm cache to clean up matching entries recorded by setup. T3 Code cleanup requires a fresh approval. Manually edited, unrecognized or unavailable client entries stay in place. Reinstalling lets you reuse the existing login. To retire the account on this machine, follow these steps.

1. Remove any remaining `telegram` entries from your clients. End its session in Telegram under **Settings › Devices**. Repeat for each configured account.
2. Check `~/.config/gramgrep` (Windows `$HOME\.config\gramgrep`). The default files include `.env`, account sessions and `data/`. Check any custom session, mirror, watch, audit and download paths in your configuration. Keep backups private.
3. If you want to delete local data, close all copies of the server first. Review the folder for unrelated files and remove only the files you intend to discard. Include SQLite sidecars next to their databases. Deleting a session file alone leaves the Telegram authorization active.

If the script cannot verify the launcher or its uv receipt, run `uv tool list --show-paths`. Use the original OS account and the same `UV_TOOL_DIR` and `UV_TOOL_BIN_DIR` settings you used for installation. Manage a custom environment, checkout or container with the tools that created it.

## Publishing a stable version

1. Keep `pyproject.toml`, `gramgrep.__version__`, the lockfile and the [packaged changelog](../gramgrep/CHANGELOG.md) in sync. Both [Bash](../install.sh) and [PowerShell](../install.ps1) select the newest stable tag. Run [the test suite](../README.md#development) and `uv build`. Check the packaged notes with `gramgrep update --changelog`.
2. Tag the tested commit on `main` with a new `vMAJOR.MINOR.PATCH` and push the tag. The updater can discover it immediately. Treat published tags as immutable.
3. Publish a stable [GitHub Release](https://github.com/kxddry/gramgrep/releases) for that tag. Use the matching changelog section, including migration warnings, and make links absolute. For the newest version, run `gh release create "$tag" --verify-tag --latest --title "$title" --notes-file "$notes_file"` from the repository.
4. Verify both channels. Check that [Latest](https://github.com/kxddry/gramgrep/releases/latest) opens the new release and that `gramgrep update --json` reports its version and commit.
