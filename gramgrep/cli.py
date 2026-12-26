"""CLI entrypoint for gramgrep (Streamable HTTP and stdio transports)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import uvicorn

from gramgrep import __version__, lifecycle
from gramgrep.config import AppConfig, load_config

logger = logging.getLogger(__name__)

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_SUBCOMMANDS = frozenset({"serve", "stop", "proxy", "setup", "init", "auth", "doctor", "config", "update"})
_SUBCOMMAND_HELP = """subcommands:
  setup    Sign in, check the installation and connect an MCP client
  serve    Run the MCP server (default when invoked without a subcommand)
  proxy    Connect a stdio client to your local authenticated HTTP server
  stop     Gracefully stop a standalone HTTP server from this installation
  init     Interactive Telegram login wizard and .env setup
  auth     Alias for init (add or re-authenticate an account)
  doctor   Run environment, config, session, DB, and connectivity checks
  config   Print copy-pasteable MCP client configuration snippets
  update   Check stable versions, read release notes or apply an upgrade

Run 'gramgrep <subcommand> --help' for subcommand options."""


class _UtcFormatter(logging.Formatter):
    converter = staticmethod(time.gmtime)


def configure_logging(level_name: str = "INFO") -> int:
    """Configure concise structured logging strictly to stderr (keeps stdio clean)."""
    normalized = level_name.strip().upper()
    if normalized not in _LOG_LEVELS:
        raise ValueError(f"Invalid log level '{level_name}'. Expected one of: {', '.join(_LOG_LEVELS)}")
    level = getattr(logging, normalized)

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        _UtcFormatter(
            fmt="%(asctime)s level=%(levelname)s logger=%(name)s msg=%(message)s",
            datefmt="%Y-%m-%dT%H:%M:%SZ",
        )
    )
    logging.basicConfig(level=level, handlers=[handler], force=True)

    # Keep verbose third-party transport loggers quiet unless DEBUG is requested.
    if level >= logging.INFO:
        logging.getLogger("telethon").setLevel(logging.WARNING)
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)

    return level


def build_parser(*, prog: str = "gramgrep") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Telegram MCP server with SQLite FTS5 mirror and Streamable HTTP / stdio transports.",
        epilog=_SUBCOMMAND_HELP if prog == "gramgrep" else None,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"gramgrep {__version__}",
    )
    parser.add_argument(
        "--transport",
        choices=("http", "stdio"),
        default=None,
        help="Transport mode (overrides MCP_TRANSPORT env var).",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="HTTP bind host (overrides MCP_HOST env var).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP bind port (overrides MCP_PORT env var).",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Path to .env configuration file.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        help="Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL). Default: INFO.",
    )
    return parser


def apply_cli_overrides(cfg: AppConfig, args: argparse.Namespace) -> AppConfig:
    """Return a copy of AppConfig with any explicit CLI flag overrides applied."""
    http_updates: dict[str, Any] = {}
    if args.transport is not None:
        http_updates["transport"] = args.transport
    if args.host is not None:
        http_updates["host"] = args.host
    if args.port is not None:
        http_updates["port"] = args.port
    if not http_updates:
        return cfg
    return replace(cfg, http=replace(cfg.http, **http_updates))


def _run_serve(args: argparse.Namespace) -> None:
    configure_logging(args.log_level)

    cfg = load_config(env_file=args.env_file)
    cfg = apply_cli_overrides(cfg, args)

    transport = cfg.http.transport.lower()
    if transport not in ("http", "stdio"):
        raise SystemExit(f"Unsupported transport '{transport}'. Expected 'http' or 'stdio'.")

    try:
        with lifecycle.register(cfg, args.log_level) as state:
            _serve(cfg, args, state)
    except lifecycle.LifecycleError as exc:
        raise SystemExit(str(exc)) from exc


def _run_http(app: Any, *, state: Path | None, **options: Any) -> None:
    async def check_stop() -> None:
        # Uvicorn calls this after binding and then on its main loop.
        if state is not None:
            if not state.with_suffix(".ready").exists():
                state.with_suffix(".ready").touch()
            if state.with_suffix(".stop").exists():
                server.should_exit = True

    server = uvicorn.Server(uvicorn.Config(app, callback_notify=check_stop, timeout_notify=1, **options))
    server.run()
    if not server.started:
        raise SystemExit("HTTP server startup failed.")


def _serve(cfg: AppConfig, args: argparse.Namespace, state: Path | None) -> None:
    from gramgrep.server import build_server
    from gramgrep.transport import create_http_app

    server, _ctx = build_server(cfg)

    try:
        if cfg.http.transport == "stdio":
            logger.info("Starting gramgrep %s over stdio", __version__)
            asyncio.run(server.run_stdio_async())
            return

        app = create_http_app(server, cfg.http)
        if cfg.http.host.strip().lower() not in {"127.0.0.1", "localhost", "::1"} and not cfg.http.http_token:
            logger.warning(
                "Binding gramgrep HTTP server to non-loopback host '%s' without "
                "TELEGRAM_MCP_HTTP_TOKEN; all /mcp requests will be unauthenticated. "
                "Set TELEGRAM_MCP_HTTP_TOKEN before exposing on a non-loopback interface.",
                cfg.http.host,
            )
        logger.info(
            "Starting gramgrep %s over Streamable HTTP on %s:%d",
            __version__,
            cfg.http.host,
            cfg.http.port,
        )
        _run_http(
            app,
            state=state,
            host=cfg.http.host,
            port=cfg.http.port,
            log_level=args.log_level.lower(),
            access_log=False,
            timeout_graceful_shutdown=5,
            timeout_keep_alive=15,
        )
    except KeyboardInterrupt:
        logger.info("gramgrep interrupted; shutting down")


def main(argv: list[str] | None = None) -> None:
    tokens = list(sys.argv[1:]) if argv is None else list(argv)

    # Windows pipes use the active code page by default. Keep paths and release notes intact.
    if sys.platform == "win32" and tokens and tokens[0] in _SUBCOMMANDS - {"serve", "proxy"}:
        for stream in (sys.stdout, sys.stderr):
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure and not stream.isatty():
                reconfigure(encoding="utf-8")

    if tokens and tokens[0] in _SUBCOMMANDS:
        subcmd = tokens[0]
        rest = tokens[1:]
        if subcmd == "proxy":
            from gramgrep.cli_proxy import run_proxy_cli

            run_proxy_cli(rest)
            return
        if subcmd == "serve":
            parser = build_parser(prog="gramgrep serve")
            args = parser.parse_args(rest)
            _run_serve(args)
            return

        if subcmd == "stop":
            argparse.ArgumentParser(prog="gramgrep stop").parse_args(rest)
            try:
                with lifecycle.maintenance(Path(sys.prefix).resolve()) as directory:
                    stopped = lifecycle.stop_server(directory, for_update=False)
            except lifecycle.LifecycleError as exc:
                raise SystemExit(str(exc)) from exc
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise SystemExit("Could not verify local server state.") from exc
            print("HTTP server stopped." if stopped else "No registered HTTP server is running.")
            return

        if subcmd == "update":
            from gramgrep.cli_update import run_update_cli

            if rc := run_update_cli(rest):
                raise SystemExit(rc)
            return

        if subcmd == "setup":
            from gramgrep.cli_setup import run_setup_cli

            if rc := run_setup_cli(rest):
                raise SystemExit(rc)
            return

        from gramgrep.cli_wizard import run_config_cli, run_doctor_cli, run_init_cli

        if subcmd in {"init", "auth"}:
            rc = run_init_cli(rest, prog=f"gramgrep {subcmd}")
        elif subcmd == "doctor":
            rc = run_doctor_cli(rest, prog="gramgrep doctor")
        else:
            rc = run_config_cli(rest, prog="gramgrep config")

        if rc != 0:
            raise SystemExit(rc)
        return

    parser = build_parser()
    args = parser.parse_args(tokens)
    _run_serve(args)


if __name__ == "__main__":
    main()
