# Running Gramgrep

[Install a standalone tool](../README.md#install) or use a local checkout. Use one process per Telegram session. For multiple MCP clients, share one authenticated Streamable HTTP endpoint. [Review permissions](../SECURITY.md) before connecting anyone else.

## Local checkout

```bash
git clone https://github.com/kxddry/gramgrep.git
cd gramgrep
uv sync --locked
uv run gramgrep init --account personal
uv run gramgrep doctor --offline
uv run gramgrep setup
```

`setup` checks the installation, signs in if needed and registers a client. Skip client changes during `setup` if you only want a config snippet: `uv run gramgrep config --mode stdio --client cursor --env-file ~/.config/gramgrep/.env`.

Prefix the following commands with `uv run` inside the checkout, or use `.venv/bin/gramgrep` on POSIX and `.venv\Scripts\gramgrep.exe` on Windows. Install `ffmpeg` and `ffprobe` on the host for video grids, single frames and speech extraction. Docker includes both. Use an FFmpeg build with the `scdet` and `metadata` filters. Voice note waveforms also use `fd:` input and `astats`. On small hosts, budget for one FFmpeg subprocess alongside the server. Check `health().data.process.rss_mb` for the server and your service manager for the full process group. The derived JPEG cache has an 8 MiB limit.

For manual setup, copy [the configuration template](../.env.example) to a private `.env` file. Use mode `0600` on POSIX. On Windows, restrict the containing folder to your user and administrators. Set API credentials, one authorized session per account and private data paths. A new `gramgrep init` stores its default data directory next to the configuration file. Relative `TG_DATA_DIR` paths resolve against the server's working directory. Supply `--env-file` when you run outside the configuration directory.

## Streamable HTTP

During sign-in or `init`, answer **y** to `Share one HTTP server across several clients?` to generate a Bearer token. For an existing installation, set a private random `TELEGRAM_MCP_HTTP_TOKEN`. An empty token leaves the endpoint unauthenticated.

```bash
gramgrep config --mode http --client t3-code --env-file .env
gramgrep serve --transport http --host 127.0.0.1 --port 8765 --env-file .env
```

Use the generated configuration with the token from your environment file. Client snippets contain a placeholder. The default endpoint is `http://127.0.0.1:8765/mcp`. The process probe at `/healthz` checks liveness. Use the authenticated `health` tool for account connectivity, mirror progress and version status.

Use TLS, network restrictions and the correct `MCP_ALLOWED_HOSTS` and `MCP_ALLOWED_ORIGINS` when proxying the service. Run `gramgrep doctor` without `--offline` only when Telegram connections are appropriate and sessions are free.

## systemd

This example keeps a checkout at `/srv/gramgrep` and private state under `/var/lib/gramgrep`. Give the dedicated `gramgrep` user read and execute access to the install and write access to its private state. Initialize the account as that user with `--env-file /var/lib/gramgrep/.env` and an HTTP token. Use absolute state paths. Save the unit as `/etc/systemd/system/gramgrep.service`.

```ini
[Unit]
Description=Gramgrep Telegram MCP server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=gramgrep
UMask=0077
WorkingDirectory=/srv/gramgrep
ExecStart=/srv/gramgrep/.venv/bin/gramgrep --transport http --host 127.0.0.1 --port 8765 --env-file /var/lib/gramgrep/.env
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/var/lib/gramgrep

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now gramgrep
curl --fail http://127.0.0.1:8765/healthz
```

If you enable persistent transfers, configure a dedicated writable directory for them and add it to `ReadWritePaths`. Keep credentials and databases outside that directory.

## Docker

Build from a checkout. For a fresh host setup, run the following as a non-root user and enable the Bearer token in the wizard. For existing accounts, mount the directory containing their session files and reuse the configured session names.

```bash
set -euo pipefail
umask 077
mkdir -p data sessions
uv run gramgrep init --account personal --session-dir ./sessions
docker build -t gramgrep:local .
docker run -d \
  --name gramgrep \
  --restart unless-stopped \
  --user "$(id -u):$(id -g)" \
  -p 127.0.0.1:8765:8765 \
  -v "$PWD/.env:/config/gramgrep.env:ro" \
  -e TG_ENV_FILE=/config/gramgrep.env \
  -e MCP_HOST=0.0.0.0 \
  -e TG_DATA_DIR=/data \
  -e TELEGRAM_SESSION_DIR=/sessions \
  -v "$PWD/data:/data" \
  -v "$PWD/sessions:/sessions" \
  gramgrep:local
```

The server reads the wizard's environment file through a read-only mount. Set explicit database and audit paths inside `/data` if you override their defaults. The image defaults to UID/GID 10001. The command above uses the host user's IDs for the bind mounts.

For upgrades, follow the [backup steps](updating.md#before-installing), build the desired stable tag and recreate the container with the original private mounts.
